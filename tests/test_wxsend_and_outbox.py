from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator
from unittest import mock

if os.name == "nt":
    import msvcrt

    fcntl = None  # type: ignore[assignment]
else:
    import fcntl

    msvcrt = None  # type: ignore[assignment]

REPO_ROOT = Path(__file__).resolve().parent.parent
WXSEND_BIN = REPO_ROOT / "wxsend"
OUTBOX_SCRIPT = REPO_ROOT / "src" / "outbox.py"

sys.path.insert(0, str(REPO_ROOT / "src"))
import outbox as outbox_mod  # noqa: E402
from outbox import MAX_ATTACHMENTS_BYTES, OutboxLockError, OutboxQueue  # noqa: E402


def _write_fake_wxsend(dir_path: Path, name: str, py_body: str) -> Path:
    if os.name == "nt":
        py_path = dir_path / f"{name}.py"
        py_path.write_text(py_body, encoding="utf-8")
        cmd_path = dir_path / f"{name}.cmd"
        cmd_path.write_text(
            f'@echo off\r\n"{sys.executable}" "{py_path}" %*\r\nexit /b %ERRORLEVEL%\r\n',
            encoding="utf-8",
        )
        return cmd_path
    script_path = dir_path / f"{name}.py"
    script_path.write_text("#!/usr/bin/env python3\n" + py_body, encoding="utf-8")
    script_path.chmod(0o755)
    return script_path


def _try_symlink(link_path: Path, target: Path) -> bool:
    try:
        link_path.symlink_to(target)
        return True
    except OSError as exc:
        if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
            return False
        raise


@contextmanager
def _hold_external_lock(lock_path: Path) -> Iterator[None]:
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_BINARY", 0)
    fd = os.open(lock_path, flags, 0o600)
    try:
        if os.name == "nt":
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"\0")
                os.lseek(fd, 0, os.SEEK_SET)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        try:
            if os.name == "nt":
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _ensure_wxsend_built() -> Path:
    if not WXSEND_BIN.exists():
        subprocess.run(["make", "wxsend"], cwd=REPO_ROOT, check=True)
    return WXSEND_BIN


def _run_wxsend(
    args: list[str],
    stdin_text: str | None = None,
    env_overrides: Dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    if env_overrides:
        env.update(env_overrides)
    return subprocess.run(
        [str(WXSEND_BIN), *args],
        input=stdin_text,
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
    )


class TestOutboxQueue(unittest.TestCase):
    def test_enqueue_permissions_and_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "outbox"
            attachment = Path(tmp) / "note.txt"
            attachment.write_text("hello attachment", encoding="utf-8")

            q = OutboxQueue(base)
            if os.name != "nt":
                for d in (q.base_dir, q.queue_dir, q.archive_dir, q.failed_dir):
                    self.assertEqual(stat.S_IMODE(d.stat().st_mode), 0o700)

            item = q.enqueue(
                target="filehelper",
                body="draft body",
                display_name="File Transfer",
                attachments=[str(attachment)],
                draft_only=True,
                metadata={"source": "unit-test"},
            )
            queued_files = list(q.queue_dir.glob("*.json"))
            self.assertEqual(len(queued_files), 1)
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(queued_files[0].stat().st_mode), 0o600)

            listed = q.list_queue()
            self.assertEqual(len(listed), 1)
            self.assertEqual(listed[0]["id"], item["id"])
            self.assertTrue(listed[0]["draft_only"])
            self.assertEqual(listed[0]["attachments"], [str(attachment)])

            st = q.status()
            self.assertEqual(st["queued"], 1)
            self.assertEqual(st["archived"], 0)
            self.assertEqual(st["failed"], 0)
            self.assertFalse(st["locked"])

    def test_enqueue_rejects_invalid_attachments(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            q = OutboxQueue(Path(tmp) / "outbox")

            real_file = Path(tmp) / "real.txt"
            real_file.write_text("payload", encoding="utf-8")
            empty_file = Path(tmp) / "empty.txt"
            empty_file.write_bytes(b"")
            sym_file = Path(tmp) / "sym.txt"
            has_symlink = _try_symlink(sym_file, real_file)
            sub_dir = Path(tmp) / "folder"
            sub_dir.mkdir()

            with self.assertRaises(ValueError):
                q.enqueue("filehelper", "hi", attachments=[str(empty_file)])

            if has_symlink:
                with self.assertRaises(ValueError):
                    q.enqueue("filehelper", "hi", attachments=[str(sym_file)])

            with self.assertRaises(ValueError):
                q.enqueue("filehelper", "hi", attachments=[str(Path(tmp) / "missing.txt")])

            with self.assertRaises(ValueError):
                q.enqueue("filehelper", "hi", attachments=["relative/file.txt"])

            with self.assertRaises(ValueError):
                q.enqueue("filehelper", "hi", attachments=[str(sub_dir)])

            with self.assertRaises(ValueError):
                q.enqueue("filehelper", "hi", attachments=[str(real_file)] * 10)

            sparse = Path(tmp) / "oversize.bin"
            with sparse.open("wb") as fh:
                fh.truncate(MAX_ATTACHMENTS_BYTES + 1)
            with self.assertRaises(ValueError):
                q.enqueue("filehelper", "hi", attachments=[str(sparse)])

            with self.assertRaises(ValueError):
                q.enqueue("filehelper", "")

    def test_atomic_drain_to_archive_and_failed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            q = OutboxQueue(Path(tmp) / "outbox")
            item_sent = q.enqueue("filehelper", "msg-1", display_name="File Transfer")
            item_staged = q.enqueue("filehelper", "msg-2", display_name="File Transfer", draft_only=True)
            item_fail = q.enqueue("alice", "msg-3", display_name="Alice")

            def fake_sender(item: Dict[str, Any]) -> Dict[str, Any]:
                if item["id"] == item_sent["id"]:
                    return {"state": "sent", "target": item["target"], "verify_method": "ax"}
                if item["id"] == item_staged["id"]:
                    return {"state": "staged", "target": item["target"], "verify_method": "ocr"}
                return {"state": "failed", "detail": "header mismatch", "exit_code": 6}

            summary = q.drain(sender=fake_sender)
            self.assertEqual(summary["processed"], 3)
            self.assertEqual(summary["succeeded"], 2)
            self.assertEqual(summary["failed"], 1)
            self.assertEqual(q.list_queue(), [])

            st = q.status()
            self.assertEqual(st["queued"], 0)
            self.assertEqual(st["archived"], 2)
            self.assertEqual(st["failed"], 1)

            archived_sent = json.loads((q.archive_dir / f"{item_sent['id']}.json").read_text("utf-8"))
            self.assertEqual(archived_sent["status"], "sent")
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE((q.archive_dir / f"{item_sent['id']}.json").stat().st_mode), 0o600)

            archived_staged = json.loads((q.archive_dir / f"{item_staged['id']}.json").read_text("utf-8"))
            self.assertEqual(archived_staged["status"], "staged")

            failed_item = json.loads((q.failed_dir / f"{item_fail['id']}.json").read_text("utf-8"))
            self.assertEqual(failed_item["status"], "failed")
            self.assertEqual(failed_item["error"], "header mismatch")
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE((q.failed_dir / f"{item_fail['id']}.json").stat().st_mode), 0o600)

    def test_drain_limit_corrupted_json_and_three_arg_sender(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            q = OutboxQueue(Path(tmp) / "outbox")
            first = q.enqueue("filehelper", "first", display_name="File Transfer")
            second = q.enqueue("filehelper", "second", display_name="File Transfer")

            seen: list[tuple[str, str, str]] = []

            def three_arg_sender(target: str, body: str, display_name: str) -> tuple[bool, str]:
                seen.append((target, body, display_name))
                return True, "sent"

            part = q.drain(sender=three_arg_sender, limit=1)
            self.assertEqual(part["processed"], 1)
            self.assertEqual(part["succeeded"], 1)
            self.assertEqual(seen, [("filehelper", "first", "File Transfer")])
            remaining = q.list_queue()
            self.assertEqual([x["id"] for x in remaining], [second["id"]])

            # Corrupted queue file moves to failed/ cleanly without aborting drain.
            (q.queue_dir / "9999999999999999-corrupt.json").write_text("{not-json", encoding="utf-8")
            rest = q.drain(sender=three_arg_sender)
            self.assertEqual(rest["processed"], 2)
            self.assertEqual(rest["succeeded"], 1)
            self.assertEqual(rest["failed"], 1)
            self.assertEqual(first["id"] in [p.stem for p in q.archive_dir.glob("*.json")], True)
            self.assertTrue((q.failed_dir / "9999999999999999-corrupt.json").exists())

    def test_list_and_status_resilient_to_malformed_and_non_dict_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            q = OutboxQueue(Path(tmp) / "outbox")
            good = q.enqueue("filehelper", "good item")
            (q.queue_dir / "bad-syntax.json").write_text("{broken", encoding="utf-8")
            (q.queue_dir / "bad-list.json").write_text("[1, 2, 3]", encoding="utf-8")
            # Dangling symlink inside queue_dir triggers FileNotFoundError/OSError on read_text
            _try_symlink(q.queue_dir / "dangling.json", Path(tmp) / "nonexistent.json")

            listed = q.list_queue()
            self.assertEqual([x["id"] for x in listed], [good["id"]])

            st = q.status()
            self.assertEqual(st["queued"], 1)
            self.assertEqual(st["malformed"], 2)
            self.assertEqual([x["id"] for x in st["items"]], [good["id"]])

    def test_drain_honors_mode_stage_and_cli_rejects_negative_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            q = OutboxQueue(Path(tmp) / "outbox")
            # Simulate queued record using explicit mode="stage" instead of draft_only flag.
            item = q.enqueue("filehelper", "via mode", display_name="File Transfer")
            item_path = q.queue_dir / f"{item['id']}.json"
            data = json.loads(item_path.read_text("utf-8"))
            data["mode"] = "stage"
            item_path.write_text(json.dumps(data), encoding="utf-8")

            fake_bin = _write_fake_wxsend(
                Path(tmp),
                "fake_wxsend_mode",
                "import json, sys\n"
                "req = json.loads(sys.stdin.read())\n"
                "assert req.get('mode') == 'stage'\n"
                "print(json.dumps({'state': 'staged', 'target': req['target'], 'verify_method': 'ax'}))\n",
            )

            summary = q.drain(bin_path=str(fake_bin))
            self.assertEqual(summary["succeeded"], 1)
            archived = json.loads((q.archive_dir / f"{item['id']}.json").read_text("utf-8"))
            self.assertEqual(archived["status"], "staged")

            bad_limit = subprocess.run(
                [
                    sys.executable,
                    str(OUTBOX_SCRIPT),
                    "--base-dir",
                    str(q.base_dir),
                    "drain",
                    "--limit",
                    "-1",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(bad_limit.returncode, 2)

    def test_drain_via_wxsend_binary_contract_and_flock_contention(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            q = OutboxQueue(Path(tmp) / "outbox")
            item = q.enqueue("filehelper", "via script", display_name="File Transfer", draft_only=True)

            fake_bin = _write_fake_wxsend(
                Path(tmp),
                "fake_wxsend",
                "import json, sys\n"
                "req = json.loads(sys.stdin.read())\n"
                "assert req.get('draft_only') is True\n"
                "print(json.dumps({'state': 'staged', 'target': req['target'], 'verify_method': 'ax'}))\n",
            )

            summary = q.drain(bin_path=str(fake_bin))
            self.assertEqual(summary["succeeded"], 1)
            self.assertEqual(q.status()["archived"], 1)
            archived = json.loads((q.archive_dir / f"{item['id']}.json").read_text("utf-8"))
            self.assertEqual(archived["status"], "staged")

            # Enqueue another item, hold drain.lock externally, verify lock contention.
            q.enqueue("filehelper", "blocked by lock")
            with _hold_external_lock(q.lock_path):
                self.assertTrue(q.status()["locked"])
                with self.assertRaises(OutboxLockError):
                    q.drain(bin_path=str(fake_bin))

                cli_proc = subprocess.run(
                    [sys.executable, str(OUTBOX_SCRIPT), "--base-dir", str(q.base_dir), "drain"],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(cli_proc.returncode, 8)
                self.assertEqual(len(q.list_queue()), 1)

            self.assertFalse(q.status()["locked"])

    def test_outbox_cli_enqueue_list_status_drain(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "cli-outbox"
            env = os.environ.copy()
            env["WS_OUTBOX_DIR"] = str(base)

            enq = subprocess.run(
                [
                    sys.executable,
                    str(OUTBOX_SCRIPT),
                    "enqueue",
                    "--target",
                    "filehelper",
                    "--display-name",
                    "File Transfer",
                    "--body",
                    "cli test",
                    "--draft-only",
                ],
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )
            enq_data = json.loads(enq.stdout)
            self.assertEqual(enq_data["target"], "filehelper")

            bad_sym = Path(tmp) / "bad-link.txt"
            target_file = Path(tmp) / "target.txt"
            target_file.write_text("ok", encoding="utf-8")
            if _try_symlink(bad_sym, target_file):
                bad_enq = subprocess.run(
                    [
                        sys.executable,
                        str(OUTBOX_SCRIPT),
                        "enqueue",
                        "--target",
                        "filehelper",
                        "--attachment",
                        str(bad_sym),
                    ],
                    capture_output=True,
                    text=True,
                    env=env,
                )
                self.assertEqual(bad_enq.returncode, 2)

            listed = subprocess.run(
                [sys.executable, str(OUTBOX_SCRIPT), "list"],
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )
            self.assertEqual(len(json.loads(listed.stdout)), 1)

            status_proc = subprocess.run(
                [sys.executable, str(OUTBOX_SCRIPT), "status"],
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )
            self.assertEqual(json.loads(status_proc.stdout)["queued"], 1)

    def test_in_process_drain_lock_contention_and_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            q = OutboxQueue(Path(tmp) / "outbox")
            q.enqueue("filehelper", "locked test")
            self.assertFalse(q.status()["locked"])

            handle = q._acquire_drain_lock()
            try:
                self.assertTrue(q.status()["locked"])
                with self.assertRaises(OutboxLockError):
                    q.drain(sender=lambda _item: (True, "sent"))
            finally:
                q._release_drain_lock(handle)

            self.assertFalse(q.status()["locked"])
            summary = q.drain(sender=lambda _item: (True, "sent"))
            self.assertEqual(summary["succeeded"], 1)

    def test_windows_default_outbox_dir_and_missing_wxsend_hint(self) -> None:
        with mock.patch.object(outbox_mod.sys, "platform", "win32"):
            with mock.patch.dict(os.environ, {"LOCALAPPDATA": r"C:\LocalData"}, clear=False):
                self.assertEqual(
                    outbox_mod._default_outbox_dir(),
                    os.path.join(r"C:\LocalData", "wechat-send-bridge", "outbox"),
                )
            with mock.patch.dict(os.environ, {"LOCALAPPDATA": ""}, clear=False):
                self.assertEqual(
                    outbox_mod._default_outbox_dir(),
                    os.path.join("~", "AppData", "Local", "wechat-send-bridge", "outbox"),
                )

            with (
                mock.patch.dict(os.environ, {"WXSEND_BIN": ""}, clear=False),
                mock.patch.object(outbox_mod.os.path, "exists", return_value=False),
            ):
                ok, detail, result = outbox_mod._run_wxsend_json(
                    {"target": "filehelper", "body": "hello"}
                )
            self.assertFalse(ok)
            self.assertIn("wxsend is macOS-only", detail)
            self.assertIn("BRIDGE_TRANSPORT=ilink", detail)
            self.assertEqual(result["state"], "failed")


@unittest.skipUnless(sys.platform == "darwin", "wxsend binary is macOS-only")
class TestWxsendCLIValidation(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        _ensure_wxsend_built()

    def test_invalid_env_modes_exit_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = str(Path(tmp) / "gui.lock")
            base_env = {"WS_GUI_LOCK_PATH": lock_path, "WS_GUI_LOCK_TIMEOUT_SEC": "0.1"}

            for env_key in ("WS_VERIFY_TARGET", "WS_OPEN_MODE", "WS_SUBMIT_MODE", "WS_ATTACH_MODE"):
                proc = _run_wxsend(
                    ["bounds"],
                    env_overrides={**base_env, env_key: "invalid_value"},
                )
                self.assertEqual(proc.returncode, 2, msg=f"{env_key}: {proc.stderr}")

                json_proc = _run_wxsend(
                    ["json"],
                    stdin_text=json.dumps({"target": "filehelper", "body": "hi"}),
                    env_overrides={**base_env, env_key: "invalid_value"},
                )
                self.assertEqual(json_proc.returncode, 2, msg=f"{env_key} json: {json_proc.stderr}")
                parsed = json.loads(json_proc.stdout.strip())
                self.assertEqual(parsed["state"], "failed")
                self.assertEqual(parsed["exit_code"], 2)

            # WS_OPEN_MODE=ocr requires WS_VERIFY_TARGET != off on mutating open/json commands
            for bad_args, bad_stdin in ((["open", "File Transfer"], None), (["json"], json.dumps({"target": "filehelper", "body": "hi"}))):
                ocr_no_verify = _run_wxsend(
                    bad_args,
                    stdin_text=bad_stdin,
                    env_overrides={
                        **base_env,
                        "WS_OPEN_MODE": "ocr",
                        "WS_VERIFY_TARGET": "off",
                    },
                )
                self.assertEqual(ocr_no_verify.returncode, 2, msg=ocr_no_verify.stderr)

            # WS_OPEN_MODE=ocr with verification and WS_SIDEBAR_* pass validation and reach GUI lock (exit 8)
            held_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(held_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                ocr_open = _run_wxsend(
                    ["open", "File Transfer"],
                    env_overrides={
                        **base_env,
                        "WS_OPEN_MODE": "ocr",
                        "WS_SIDEBAR_DX": "56",
                        "WS_SIDEBAR_DY": "56",
                        "WS_SIDEBAR_W": "254",
                        "WS_SIDEBAR_H": "700",
                    },
                )
                self.assertEqual(ocr_open.returncode, 8, msg=ocr_open.stderr)
            finally:
                fcntl.flock(held_fd, fcntl.LOCK_UN)
                os.close(held_fd)

    def test_empty_and_malformed_json_exit_2(self) -> None:
        for payload in ("", "not-json", json.dumps({"target": "filehelper", "body": ""})):
            proc = _run_wxsend(["json"], stdin_text=payload)
            self.assertEqual(proc.returncode, 2)
            parsed = json.loads(proc.stdout.strip())
            self.assertEqual(parsed["state"], "failed")
            self.assertEqual(parsed["exit_code"], 2)

        bad_mode = _run_wxsend(
            ["json"],
            stdin_text=json.dumps({"target": "filehelper", "body": "hi", "mode": "explode"}),
        )
        self.assertEqual(bad_mode.returncode, 2)
        self.assertEqual(json.loads(bad_mode.stdout.strip())["exit_code"], 2)

    def test_attachment_validation_exits_2_before_gui_lock_or_window(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "held.lock"
            held_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(held_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                lock_env = {
                    "WS_GUI_LOCK_PATH": str(lock_path),
                    "WS_GUI_LOCK_TIMEOUT_SEC": "0.1",
                }

                real_file = Path(tmp) / "good.txt"
                real_file.write_text("data", encoding="utf-8")
                empty_file = Path(tmp) / "empty.txt"
                empty_file.write_bytes(b"")
                sym_file = Path(tmp) / "sym.txt"
                sym_file.symlink_to(real_file)
                dir_path = Path(tmp) / "subdir"
                dir_path.mkdir()
                missing_path = Path(tmp) / "missing.txt"

                for bad_path in (missing_path, sym_file, empty_file, dir_path):
                    cli_proc = _run_wxsend(["send-file", str(bad_path)], env_overrides=lock_env)
                    self.assertEqual(
                        cli_proc.returncode,
                        2,
                        msg=f"send-file {bad_path}: rc={cli_proc.returncode} err={cli_proc.stderr}",
                    )

                    json_proc = _run_wxsend(
                        ["json"],
                        stdin_text=json.dumps(
                            {"target": "filehelper", "attachments": [str(bad_path)]}
                        ),
                        env_overrides=lock_env,
                    )
                    self.assertEqual(json_proc.returncode, 2)
                    parsed = json.loads(json_proc.stdout.strip())
                    self.assertEqual(parsed["exit_code"], 2)

                too_many = _run_wxsend(
                    ["send-file", *([str(real_file)] * 10)],
                    env_overrides=lock_env,
                )
                self.assertEqual(too_many.returncode, 2)

                oversize = Path(tmp) / "oversize.bin"
                with oversize.open("wb") as fh:
                    fh.truncate(MAX_ATTACHMENTS_BYTES + 1)
                oversize_proc = _run_wxsend(
                    ["send-file", str(oversize)],
                    env_overrides=lock_env,
                )
                self.assertEqual(oversize_proc.returncode, 2)

                # Valid attachment passes validation and hits held GUI lock -> exit 8.
                valid_blocked = _run_wxsend(
                    ["json"],
                    stdin_text=json.dumps(
                        {
                            "target": "filehelper",
                            "attachments": [str(real_file)],
                            "mode": "stage",
                        }
                    ),
                    env_overrides=lock_env,
                )
                self.assertEqual(valid_blocked.returncode, 8)
                self.assertEqual(json.loads(valid_blocked.stdout.strip())["exit_code"], 8)

                # Multi-collision basenames + dotfile pass pre-lock validation cleanly.
                for sub in ("a", "b", "c"):
                    (Path(tmp) / sub).mkdir()
                col1 = Path(tmp) / "a" / "2_note.txt"
                col2 = Path(tmp) / "b" / "note.txt"
                col3 = Path(tmp) / "c" / "note.txt"
                dotfile = Path(tmp) / ".hidden"
                for p, content in ((col1, "1"), (col2, "2"), (col3, "3"), (dotfile, "4")):
                    p.write_text(content, encoding="utf-8")

                q = OutboxQueue(Path(tmp) / "collision-outbox")
                queued = q.enqueue(
                    "filehelper",
                    "",
                    attachments=[str(col1), str(col2), str(col3), str(dotfile)],
                )
                self.assertEqual(len(queued["attachments"]), 4)

                col_proc = _run_wxsend(
                    ["send-file", str(col1), str(col2), str(col3), str(dotfile)],
                    env_overrides=lock_env,
                )
                self.assertEqual(col_proc.returncode, 8, msg=col_proc.stderr)
            finally:
                fcntl.flock(held_fd, fcntl.LOCK_UN)
                os.close(held_fd)

    def test_missing_subcommand_args_and_invalid_json_types_exit_2(self) -> None:
        for args in ([], ["unknown"], ["verify"], ["open"], ["send"], ["stage"], ["send-file"]):
            proc = _run_wxsend(args)
            self.assertEqual(proc.returncode, 2, msg=f"args={args}")

        for bad_obj in (
            {"target": "filehelper", "body": "hi", "attachments": "not-a-list"},
            {"target": "filehelper", "body": "hi", "draft_only": "yes"},
            {"target": "filehelper", "body": 123},
        ):
            proc = _run_wxsend(["json"], stdin_text=json.dumps(bad_obj))
            self.assertEqual(proc.returncode, 2)
            self.assertEqual(json.loads(proc.stdout.strip())["exit_code"], 2)

    def test_gui_flock_contention_exits_8_and_disable_bypasses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "nested" / "gui.lock"
            lock_path.parent.mkdir(parents=True, mode=0o700)
            held_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(held_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                lock_env = {
                    "WS_GUI_LOCK_PATH": str(lock_path),
                    "WS_GUI_LOCK_TIMEOUT_SEC": "0.15",
                }

                for args in (["open", "File Transfer"], ["send", "hi"], ["stage", "draft"]):
                    proc = _run_wxsend(args, env_overrides=lock_env)
                    self.assertEqual(proc.returncode, 8, msg=f"{args}: {proc.stderr}")

                json_proc = _run_wxsend(
                    ["json"],
                    stdin_text=json.dumps({"target": "filehelper", "body": "hi"}),
                    env_overrides=lock_env,
                )
                self.assertEqual(json_proc.returncode, 8, msg=json_proc.stderr)
                parsed = json.loads(json_proc.stdout.strip())
                self.assertEqual(parsed["state"], "failed")
                self.assertEqual(parsed["exit_code"], 8)
                self.assertEqual(parsed["target"], "filehelper")

                # Escape hatch WS_GUI_LOCK_DISABLE=1 skips the flock contention check.
                # Force high idle threshold so this never activates or sends if WeChat is open.
                bypass_proc = _run_wxsend(
                    ["json"],
                    stdin_text=json.dumps({"target": "filehelper", "body": "hi", "draft_only": True}),
                    env_overrides={
                        **lock_env,
                        "WS_GUI_LOCK_DISABLE": "1",
                        "WS_MIN_IDLE_SEC": "99999999",
                    },
                )
                self.assertIn(bypass_proc.returncode, (3, 4, 7))
            finally:
                fcntl.flock(held_fd, fcntl.LOCK_UN)
                os.close(held_fd)

    def test_gui_flock_creates_private_dir_and_releases_on_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "private-lock-dir"
            lock_path = lock_dir / "gui.lock"
            proc = _run_wxsend(
                ["stage", "draft"],
                env_overrides={
                    "WS_GUI_LOCK_PATH": str(lock_path),
                    "WS_GUI_LOCK_TIMEOUT_SEC": "0.5",
                    "WS_MIN_IDLE_SEC": "99999999",
                },
            )
            self.assertIn(proc.returncode, (3, 4, 7))
            self.assertEqual(stat.S_IMODE(lock_dir.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(lock_path.stat().st_mode), 0o600)

            # Verify lock was released cleanly on exit.
            check_fd = os.open(lock_path, os.O_RDWR)
            try:
                fcntl.flock(check_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(check_fd, fcntl.LOCK_UN)
            finally:
                os.close(check_fd)


if __name__ == "__main__":
    unittest.main()
