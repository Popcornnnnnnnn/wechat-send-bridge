"""Stdlib-only JSON Outbox queue with atomic private storage and cross-platform drain lock."""

from __future__ import annotations

import argparse
import errno
import inspect
import json
import os
import stat
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

if os.name == "nt":
    import msvcrt

    fcntl = None  # type: ignore[assignment]
else:
    import fcntl

    msvcrt = None  # type: ignore[assignment]

MAX_ATTACHMENTS = 9
MAX_ATTACHMENTS_BYTES = 100 * 1024 * 1024


def _default_outbox_dir() -> str:
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app_data:
            return os.path.join(local_app_data, "wechat-send-bridge", "outbox")
        return os.path.join("~", "AppData", "Local", "wechat-send-bridge", "outbox")
    return os.path.join("~", ".local", "state", "wechat-send-bridge", "outbox")


DEFAULT_OUTBOX_DIR = _default_outbox_dir()
_REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_WXSEND_BIN = str(_REPO_ROOT / "wxsend")

_LOCK_BUSY_ERRNOS = frozenset(
    err
    for err in (
        errno.EAGAIN,
        errno.EWOULDBLOCK,
        errno.EACCES,
        getattr(errno, "EDEADLK", None),
        getattr(errno, "EDEADLOCK", None),
    )
    if err is not None
)
_WIN_LOCKS_GUARD = threading.Lock()
_WIN_LOCK_TABLE: Dict[str, threading.Lock] = {}


def _get_win_thread_lock(lock_path: Path) -> threading.Lock:
    key = os.path.normcase(os.path.realpath(os.fspath(lock_path)))
    with _WIN_LOCKS_GUARD:
        lock = _WIN_LOCK_TABLE.get(key)
        if lock is None:
            lock = threading.Lock()
            _WIN_LOCK_TABLE[key] = lock
        return lock


class OutboxLockError(BlockingIOError):
    """Raised when another drainer already holds the outbox drain lock."""


def _ensure_private_dir(path: Path) -> None:
    """Create directory hierarchy and enforce 0700 permissions on POSIX."""
    if os.name == "nt":
        path.mkdir(parents=True, exist_ok=True)
    else:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(path, 0o700)


def _chmod_private_fd(fd: int) -> None:
    if os.name != "nt" and hasattr(os, "fchmod"):
        os.fchmod(fd, 0o600)


def _chmod_private_path(path: Union[str, os.PathLike[str]]) -> None:
    if os.name != "nt":
        os.chmod(path, 0o600)


def _atomic_write_json(directory: Path, filename: str, payload: Dict[str, Any]) -> Path:
    """Write JSON atomically with 0600 permissions on POSIX inside directory."""
    _ensure_private_dir(directory)
    target = directory / filename
    tmp_name = f".tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}.json"
    tmp_path = directory / tmp_name
    raw = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

    open_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(tmp_path, open_flags, 0o600)
    closed = False
    try:
        _chmod_private_fd(fd)
        view = memoryview(raw)
        written = 0
        while written < len(raw):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("short write while writing outbox JSON")
            written += n
        os.fsync(fd)
        os.close(fd)
        closed = True
        os.replace(tmp_path, target)
        _chmod_private_path(target)
    except Exception:
        if not closed:
            os.close(fd)
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return target


def _validate_attachments(attachments: Optional[Sequence[str]]) -> List[str]:
    """Validate attachment paths before queuing."""
    if attachments is None:
        return []
    if isinstance(attachments, (str, bytes)) or not isinstance(attachments, Sequence):
        raise ValueError("attachments must be a sequence of absolute file paths")
    if len(attachments) > MAX_ATTACHMENTS:
        raise ValueError(f"too many attachments ({len(attachments)} > {MAX_ATTACHMENTS})")

    normalized: List[str] = []
    total_bytes = 0
    for item in attachments:
        if not isinstance(item, str) or not item.strip():
            raise ValueError("attachment path must be a non-empty string")
        if not os.path.isabs(item):
            raise ValueError(f"attachment path must be absolute: {item}")
        try:
            st = os.lstat(item)
        except OSError as exc:
            raise ValueError(f"missing or inaccessible attachment ({item}): {exc}") from exc
        if stat.S_ISLNK(st.st_mode):
            raise ValueError(f"symlink attachment rejected: {item}")
        if stat.S_ISDIR(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise ValueError(f"attachment is not a regular file: {item}")
        if st.st_size <= 0:
            raise ValueError(f"empty file attachment rejected: {item}")
        if st.st_size > MAX_ATTACHMENTS_BYTES or total_bytes + st.st_size > MAX_ATTACHMENTS_BYTES:
            raise ValueError(f"attachments exceed {MAX_ATTACHMENTS_BYTES} bytes total limit")
        total_bytes += st.st_size
        normalized.append(item)
    return normalized


def _list_json_files(directory: Path) -> List[Path]:
    if not directory.exists():
        return []
    return sorted(
        p
        for p in directory.iterdir()
        if p.is_file() and p.suffix == ".json" and not p.name.startswith(".")
    )


def _parse_wxsend_stdout(stdout_text: str) -> Optional[Dict[str, Any]]:
    for line in reversed(stdout_text.splitlines()):
        candidate = line.strip()
        if not candidate:
            continue
        try:
            obj = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(obj, dict):
            return obj
    return None


def _run_wxsend_json(
    item: Dict[str, Any],
    bin_path: Optional[str] = None,
    timeout: float = 60.0,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Default sender invoking `wxsend json` as a subprocess."""
    resolved_bin = bin_path or os.environ.get("WXSEND_BIN") or DEFAULT_WXSEND_BIN
    if (
        sys.platform == "win32"
        and resolved_bin == DEFAULT_WXSEND_BIN
        and not os.path.exists(resolved_bin)
    ):
        detail = "wxsend is macOS-only; use BRIDGE_TRANSPORT=ilink (or onebot) on Windows"
        return False, detail, {"state": "failed", "detail": detail}
    payload: Dict[str, Any] = {
        "target": item.get("target", ""),
        "display_name": item.get("display_name") or item.get("target", ""),
        "body": item.get("body", ""),
    }
    if item.get("id"):
        payload["idempotency_key"] = item["id"]
    if item.get("attachments"):
        payload["attachments"] = item["attachments"]
    if item.get("mode") in ("send", "stage"):
        payload["mode"] = item["mode"]
    if item.get("draft_only"):
        payload["draft_only"] = True
    if isinstance(item.get("metadata"), dict) and item["metadata"]:
        payload["metadata"] = item["metadata"]

    try:
        proc = subprocess.run(
            [resolved_bin, "json"],
            input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            capture_output=True,
            timeout=timeout,
        )
    except Exception as exc:
        return False, repr(exc), {"state": "failed", "detail": repr(exc)}

    stdout_text = proc.stdout.decode("utf-8", errors="replace").strip()
    stderr_text = proc.stderr.decode("utf-8", errors="replace").strip()
    parsed = _parse_wxsend_stdout(stdout_text)

    if proc.returncode == 0 and parsed is not None and parsed.get("state") in ("sent", "staged"):
        return True, str(parsed.get("state")), parsed

    if parsed is not None and parsed.get("detail"):
        detail = str(parsed["detail"])
    else:
        detail = stderr_text or stdout_text or f"wxsend exit {proc.returncode}"
    result_obj = parsed if parsed is not None else {
        "state": "failed",
        "detail": detail,
        "exit_code": proc.returncode,
    }
    return False, detail, result_obj


def _interpret_sender_result(
    raw_result: Union[bool, Tuple[Any, ...], Dict[str, Any]]
) -> Tuple[bool, str, Dict[str, Any]]:
    if isinstance(raw_result, dict):
        state = raw_result.get("state")
        if state in ("sent", "staged") or raw_result.get("ok") is True:
            return True, str(state or "sent"), dict(raw_result)
        detail = str(raw_result.get("detail") or raw_result.get("error") or "failed")
        return False, detail, dict(raw_result)
    if isinstance(raw_result, tuple) and len(raw_result) >= 1:
        ok = bool(raw_result[0])
        detail_obj = raw_result[1] if len(raw_result) > 1 else ("sent" if ok else "failed")
        if isinstance(detail_obj, dict):
            state = detail_obj.get("state") or ("sent" if ok else "failed")
            return ok, str(detail_obj.get("detail") or state), dict(detail_obj)
        detail_str = str(detail_obj)
        return ok, detail_str, {"state": "sent" if ok else "failed", "detail": detail_str}
    if isinstance(raw_result, bool):
        state = "sent" if raw_result else "failed"
        return raw_result, state, {"state": state}
    if isinstance(raw_result, str):
        ok = not raw_result.startswith("ERR ")
        return ok, raw_result, {"state": "sent" if ok else "failed", "detail": raw_result}
    raise TypeError(f"unsupported sender return value: {type(raw_result).__name__}")


def _invoke_custom_sender(
    sender: Callable[..., Any], item: Dict[str, Any]
) -> Tuple[bool, str, Dict[str, Any]]:
    target = str(item.get("target", ""))
    body = str(item.get("body", ""))
    display_name = str(item.get("display_name") or target)
    try:
        sig = inspect.signature(sender)
        positional = [
            p
            for p in sig.parameters.values()
            if p.kind
            in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        if len(positional) >= 3:
            res = sender(target, body, display_name)
        elif len(positional) == 2:
            res = sender(target, body)
        else:
            res = sender(dict(item))
    except (ValueError, TypeError):
        res = sender(dict(item))
    return _interpret_sender_result(res)


class OutboxQueue:
    """File-backed JSON outbox with atomic moves and single-drainer flock."""

    def __init__(self, base_dir: Union[str, os.PathLike[str]]) -> None:
        self.base_dir = Path(os.path.expanduser(os.fspath(base_dir)))
        self.queue_dir = self.base_dir / "queue"
        self.archive_dir = self.base_dir / "archive"
        self.failed_dir = self.base_dir / "failed"
        self.lock_path = self.base_dir / "drain.lock"
        self._ensure_dirs()

    def _ensure_dirs(self) -> None:
        for d in (self.base_dir, self.queue_dir, self.archive_dir, self.failed_dir):
            _ensure_private_dir(d)

    def enqueue(
        self,
        target: str,
        body: str = "",
        display_name: str = "",
        attachments: Optional[Sequence[str]] = None,
        draft_only: bool = False,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Validate and enqueue a message/attachment payload with 0600 JSON storage."""
        self._ensure_dirs()
        if not isinstance(target, str) or not target.strip():
            raise ValueError("target must be a non-empty string")
        if body is None:
            body = ""
        if not isinstance(body, str):
            raise ValueError("body must be a string")
        if display_name is None:
            display_name = ""
        if not isinstance(display_name, str):
            raise ValueError("display_name must be a string")
        if metadata is not None and not isinstance(metadata, dict):
            raise ValueError("metadata must be a dict")

        clean_attachments = _validate_attachments(attachments)
        if not body and not clean_attachments:
            raise ValueError("body or at least one attachment is required")

        item_id = f"{int(time.time() * 1_000_000):016d}-{uuid.uuid4().hex[:8]}"
        record: Dict[str, Any] = {
            "id": item_id,
            "created_at": time.time(),
            "target": target.strip(),
            "display_name": display_name.strip() or target.strip(),
            "body": body,
            "attachments": clean_attachments,
            "draft_only": bool(draft_only),
            "metadata": dict(metadata) if metadata is not None else {},
        }
        _atomic_write_json(self.queue_dir, f"{item_id}.json", record)
        return record

    def _scan_queue(self) -> Tuple[List[Dict[str, Any]], int]:
        """Read valid queue dicts while tolerating vanished or malformed files."""
        items: List[Dict[str, Any]] = []
        malformed = 0
        for path in _list_json_files(self.queue_dir):
            try:
                raw_text = path.read_text(encoding="utf-8")
            except FileNotFoundError:
                continue
            except OSError:
                malformed += 1
                continue
            try:
                data = json.loads(raw_text)
            except (json.JSONDecodeError, ValueError):
                malformed += 1
                continue
            if not isinstance(data, dict):
                malformed += 1
                continue
            items.append(data)
        return items, malformed

    def list_queue(self) -> List[Dict[str, Any]]:
        """Return queued items in FIFO filename order."""
        items, _ = self._scan_queue()
        return items

    def status(self) -> Dict[str, Any]:
        """Summarize queued, archived, failed counts and drain lock state."""
        locked = False
        if self.lock_path.exists():
            if os.name == "nt":
                tlock = _get_win_thread_lock(self.lock_path)
                if not tlock.acquire(blocking=False):
                    locked = True
                else:
                    try:
                        probe_flags = os.O_RDWR | getattr(os, "O_BINARY", 0)
                        try:
                            probe_fd = os.open(self.lock_path, probe_flags)
                        except FileNotFoundError:
                            probe_fd = -1
                        except PermissionError:
                            locked = True
                            probe_fd = -1
                        if probe_fd >= 0:
                            try:
                                os.lseek(probe_fd, 0, os.SEEK_SET)
                                try:
                                    msvcrt.locking(probe_fd, msvcrt.LK_NBLCK, 1)
                                except OSError as exc:
                                    if exc.errno in _LOCK_BUSY_ERRNOS:
                                        locked = True
                                    else:
                                        raise
                                else:
                                    os.lseek(probe_fd, 0, os.SEEK_SET)
                                    msvcrt.locking(probe_fd, msvcrt.LK_UNLCK, 1)
                            finally:
                                os.close(probe_fd)
                    finally:
                        tlock.release()
            else:
                probe_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                try:
                    probe_fd = os.open(self.lock_path, probe_flags)
                except FileNotFoundError:
                    probe_fd = -1
                if probe_fd >= 0:
                    try:
                        try:
                            fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except OSError as exc:
                            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                                locked = True
                            else:
                                raise
                        else:
                            fcntl.flock(probe_fd, fcntl.LOCK_UN)
                    finally:
                        os.close(probe_fd)

        queued_items, malformed_count = self._scan_queue()
        return {
            "base_dir": str(self.base_dir),
            "queued": len(queued_items),
            "malformed": malformed_count,
            "archived": len(_list_json_files(self.archive_dir)),
            "failed": len(_list_json_files(self.failed_dir)),
            "locked": locked,
            "items": queued_items,
        }

    def _acquire_drain_lock(self) -> Any:
        self._ensure_dirs()
        if os.name == "nt":
            tlock = _get_win_thread_lock(self.lock_path)
            if not tlock.acquire(blocking=False):
                raise OutboxLockError(f"outbox drain lock busy: {self.lock_path}")
            flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_BINARY", 0)
            try:
                fd = os.open(self.lock_path, flags, 0o600)
            except PermissionError as exc:
                tlock.release()
                raise OutboxLockError(f"outbox drain lock busy: {self.lock_path}") from exc
            except BaseException:
                tlock.release()
                raise
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"\0")
                    os.lseek(fd, 0, os.SEEK_SET)
            except OSError as exc:
                os.close(fd)
                tlock.release()
                if exc.errno in _LOCK_BUSY_ERRNOS:
                    raise OutboxLockError(f"outbox drain lock busy: {self.lock_path}") from exc
                raise
            except BaseException:
                os.close(fd)
                tlock.release()
                raise
            return (fd, tlock)

        flags = os.O_CREAT | os.O_RDWR
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(self.lock_path, flags, 0o600)
        try:
            _chmod_private_fd(fd)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                raise OutboxLockError(f"outbox drain lock busy: {self.lock_path}") from exc
            raise
        except Exception:
            os.close(fd)
            raise
        return fd

    def _release_drain_lock(self, lock_handle: Any) -> None:
        if os.name == "nt":
            fd, tlock = lock_handle
            try:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                finally:
                    os.close(fd)
            finally:
                tlock.release()
            return

        try:
            fcntl.flock(lock_handle, fcntl.LOCK_UN)
        finally:
            os.close(lock_handle)

    def drain(
        self,
        sender: Optional[Callable[[Dict[str, Any]], Any]] = None,
        bin_path: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Drain queued messages under single-drainer lock to archive/ or failed/."""
        if limit is not None and limit < 0:
            raise ValueError("limit must be >= 0")

        lock_handle = self._acquire_drain_lock()
        processed = 0
        succeeded = 0
        failed = 0
        results: List[Dict[str, Any]] = []

        try:
            files = _list_json_files(self.queue_dir)
            if limit is not None:
                files = files[:limit]

            for path in files:
                processed += 1
                try:
                    raw_text = path.read_text(encoding="utf-8")
                    item = json.loads(raw_text)
                    if not isinstance(item, dict):
                        raise ValueError("queued JSON must be an object")
                except Exception as exc:
                    err_msg = f"corrupted queue item {path.name}: {exc}"
                    failed_record = {
                        "id": path.stem,
                        "status": "failed",
                        "failed_at": time.time(),
                        "error": err_msg,
                    }
                    _atomic_write_json(self.failed_dir, path.name, failed_record)
                    os.unlink(path)
                    failed += 1
                    results.append({"id": path.stem, "status": "failed", "error": err_msg})
                    continue

                item_id = str(item.get("id") or path.stem)
                try:
                    if sender is not None:
                        ok, detail, result_obj = _invoke_custom_sender(sender, item)
                    else:
                        ok, detail, result_obj = _run_wxsend_json(item, bin_path=bin_path)
                except Exception as exc:
                    ok = False
                    detail = repr(exc)
                    result_obj = {"state": "failed", "detail": detail}

                if ok:
                    default_state = (
                        "staged"
                        if (item.get("draft_only") or item.get("mode") == "stage")
                        else "sent"
                    )
                    state = str(result_obj.get("state") or default_state)
                    archived_record = dict(item)
                    archived_record["status"] = state
                    archived_record["processed_at"] = time.time()
                    archived_record["result"] = result_obj
                    _atomic_write_json(self.archive_dir, path.name, archived_record)
                    os.unlink(path)
                    succeeded += 1
                    results.append({"id": item_id, "status": state, "target": item.get("target", "")})
                else:
                    failed_record = dict(item)
                    failed_record["status"] = "failed"
                    failed_record["failed_at"] = time.time()
                    failed_record["error"] = detail
                    failed_record["result"] = result_obj
                    _atomic_write_json(self.failed_dir, path.name, failed_record)
                    os.unlink(path)
                    failed += 1
                    results.append(
                        {
                            "id": item_id,
                            "status": "failed",
                            "target": item.get("target", ""),
                            "error": detail,
                        }
                    )
        finally:
            self._release_drain_lock(lock_handle)

        return {
            "processed": processed,
            "succeeded": succeeded,
            "failed": failed,
            "results": results,
        }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Manage the wechat-send-bridge JSON outbox.")
    parser.add_argument(
        "--base-dir",
        default=os.environ.get("WS_OUTBOX_DIR") or DEFAULT_OUTBOX_DIR,
        help=f"Outbox base directory (default: $WS_OUTBOX_DIR or {DEFAULT_OUTBOX_DIR})",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_enq = sub.add_parser("enqueue", help="Enqueue a message into queue/")
    p_enq.add_argument("--target", required=True, help="Target id or display name")
    p_enq.add_argument("--body", default="", help="Message body text")
    p_enq.add_argument("--display-name", default="", help="UI display name for open/verify")
    p_enq.add_argument(
        "--attachment",
        action="append",
        default=[],
        dest="attachments",
        help="Absolute path to regular non-symlink attachment (repeatable, max 9)",
    )
    p_enq.add_argument("--draft-only", action="store_true", help="Stage without sending")
    p_enq.add_argument("--metadata", default="", help="Optional JSON object string")

    sub.add_parser("list", help="List queued items")
    sub.add_parser("status", help="Show queue/archive/failed counts and lock status")

    p_drain = sub.add_parser("drain", help="Drain queued items via wxsend json")
    p_drain.add_argument("--bin", dest="bin_path", default=None, help="Path to wxsend binary")
    p_drain.add_argument("--limit", type=int, default=None, help="Maximum items to drain")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    queue = OutboxQueue(args.base_dir)

    if args.command == "enqueue":
        meta: Optional[Dict[str, Any]] = None
        if args.metadata:
            try:
                parsed_meta = json.loads(args.metadata)
            except ValueError as exc:
                print(f"invalid --metadata JSON: {exc}", file=sys.stderr)
                return 2
            if not isinstance(parsed_meta, dict):
                print("--metadata must be a JSON object", file=sys.stderr)
                return 2
            meta = parsed_meta
        try:
            item = queue.enqueue(
                target=args.target,
                body=args.body,
                display_name=args.display_name,
                attachments=args.attachments or None,
                draft_only=args.draft_only,
                metadata=meta,
            )
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        print(json.dumps(item, ensure_ascii=False))
        return 0

    if args.command == "list":
        print(json.dumps(queue.list_queue(), ensure_ascii=False))
        return 0

    if args.command == "status":
        print(json.dumps(queue.status(), ensure_ascii=False))
        return 0

    if args.command == "drain":
        try:
            summary = queue.drain(bin_path=args.bin_path, limit=args.limit)
        except OutboxLockError as exc:
            print(str(exc), file=sys.stderr)
            print(json.dumps({"state": "locked", "detail": str(exc)}, ensure_ascii=False))
            return 8
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        print(json.dumps(summary, ensure_ascii=False))
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
