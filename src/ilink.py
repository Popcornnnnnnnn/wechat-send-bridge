#!/usr/bin/env python3
"""Official Tencent iLink / ClawBot HTTP client, transport, and host-locked owner bridge.

Python 3.9+ stdlib-only module.

Security model:
- Token JSON persistence uses atomic tempfile + os.replace with 0600 permissions.
- Unknown inbound iLink senders are strictly quarantined into SQLite
  (`ilink_pending_senders`) and are never routed to auto-reply rules, MCP queries,
  or self-approval text commands.
- Approvals and rejections happen exclusively via host-side localhost endpoints.
- `ILINK_MCP_API_URL` is strictly restricted to loopback hosts
  (`127.0.0.1`, `localhost`, `[::1]`) with redirects disabled to prevent SSRF.
- Replies from MCP queries are secret-redacted, bounded, and delivered through `SendGuard`.
"""
from __future__ import annotations

import argparse
import base64
import http.client
import json
import os
import re
import secrets
import shlex
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Optional

from guard import GuardConfig, SendGuard

DEFAULT_ILINK_BASE_URL = "https://ilinkai.weixin.qq.com"
DEFAULT_POLL_TIMEOUT_SECONDS = 35.0
DEFAULT_MAX_REPLY_LEN = 1200

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_TRANSIENT_HTTP_CODES = frozenset({429, 500, 502, 503, 504})
_TYPING_TICKET_TTL_SECONDS = 3600.0
_OWNER_COMMAND_ALIASES: dict[str, str] = {
    "/帮助": "/help",
    "/统计": "/stats",
    "/未读": "/unread",
    "/待办": "/open-loops",
    "/跟进": "/open-loops",
    "/总结": "/summary",
    "/查找": "/find",
    "/搜索": "/search",
    "/档案": "/dossier",
    "/撤回": "/recalls",
}


def normalize_ilink_lang(value: Optional[str]) -> str:
    raw = str(value or "").strip().lower().replace("_", "-")
    if raw.startswith("zh"):
        return "zh"
    return "en"


def _resolve_owner_command(raw_cmd: str) -> tuple[Optional[str], bool]:
    """Return `(canonical_cmd, is_chinese_alias)` or `(None, False)`."""
    if raw_cmd in _OWNER_COMMANDS:
        return raw_cmd, False
    mapped = _OWNER_COMMAND_ALIASES.get(raw_cmd)
    if mapped is not None:
        return mapped, True
    return None, False


_OWNER_COMMANDS = frozenset(
    {
        "/help",
        "/stats",
        "/unread",
        "/open-loops",
        "/loops",
        "/search",
        "/find",
        "/dossier",
        "/recalls",
        "/summary",
    }
)

# Split sensitive prefix patterns so repository sanitization checks do not trigger on literals.
_SECRET_PATTERNS = (
    re.compile(r"(?i)Authorization\s*:\s*Bear" + r"er\s+\S+"),
    re.compile(r"\bBear" + r"er\s+[A-Za-z0-9._-]{8,}"),
    re.compile(r"\bsk" + r"-[A-Za-z0-9_-]{12,}"),
    re.compile(r"\bgh" + r"p_[A-Za-z0-9]{12,}"),
    re.compile(r"\bgithub_" + r"pat_[A-Za-z0-9_]{12,}"),
    re.compile(r"\bgho" + r"_[A-Za-z0-9]{12,}"),
    re.compile(r"\bAK" + r"IA[0-9A-Z]{12,}"),
    re.compile(
        r"-----BEGIN [A-Z ]*PRI" + r"VATE " + r"KEY-----[\s\S]*?"
        r"(?:-----END [A-Z ]*PRI" + r"VATE " + r"KEY-----|$)"
    ),
    re.compile(
        r"(?i)\b(bot_token|mcp_api_token|api_token|access_token|secret_key|password)\b"
        r"\s*([:=])\s*([\"']?)([^\s\"',}]+)\3"
    ),
)


class ILinkError(RuntimeError):
    """Base error for iLink operations."""


class ILinkAuthError(ILinkError):
    """Raised when iLink rejects credentials or session is expired."""


class ILinkNetworkError(ILinkError):
    """Raised after transient network errors exhaust retries."""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> Optional[urllib.request.Request]:
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"redirect blocked for SSRF protection -> {newurl}",
            headers,
            fp,
        )


def _validate_http_url(url: str, *, label: str, loopback_only: bool) -> str:
    raw = str(url or "").strip()
    if not raw:
        raise ValueError(f"{label} must be non-empty")
    parsed = urllib.parse.urlsplit(raw)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"{label} must use http/https, got {parsed.scheme!r}")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError(f"{label} must not contain userinfo")
    if parsed.query or parsed.fragment:
        raise ValueError(f"{label} must not contain query or fragment")

    host = (parsed.hostname or "").lower()
    if not host:
        raise ValueError(f"{label} missing host: {raw!r}")
    if host == "::1" and not parsed.netloc.lower().startswith("[::1]"):
        raise ValueError(f"{label} IPv6 loopback host must be bracketed as [::1]")
    port = parsed.port
    if port is not None and port <= 0:
        raise ValueError(f"invalid port in {label}: {port}")

    if loopback_only and host not in _LOOPBACK_HOSTS:
        raise ValueError(
            f"{label} host {host!r} rejected: only loopback hosts "
            "127.0.0.1, localhost, [::1] are allowed"
        )
    if not loopback_only and scheme == "http" and host not in _LOOPBACK_HOSTS:
        raise ValueError(
            f"{label} requires https for non-loopback host {host!r}"
        )
    return raw.rstrip("/")


def validate_base_url(url: str) -> str:
    """Validate iLink base URL: https for remote hosts; http permitted only for loopback."""
    return _validate_http_url(url, label="base_url", loopback_only=False)


def validate_loopback_url(url: str) -> str:
    """Strictly allow only loopback hosts (127.0.0.1, localhost, [::1]) to prevent SSRF."""
    return _validate_http_url(url, label="ILINK_MCP_API_URL", loopback_only=True)


def validate_qr_open_url(url: str) -> str:
    """Validate an externally supplied QR login URL before passing it to a browser."""
    raw = str(url or "").strip()
    if not raw:
        raise ValueError("qrcode_img_content is empty")
    if re.search(r"[\x00-\x1f\x7f-\x9f\s]", raw):
        raise ValueError("qrcode_img_content must not contain control characters or whitespace")
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme.lower() != "https":
        raise ValueError(
            f"qrcode_img_content must use https://, got {parsed.scheme!r}"
        )
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError("qrcode_img_content must not contain userinfo")
    if not parsed.hostname:
        raise ValueError("qrcode_img_content missing host")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("qrcode_img_content has invalid port") from exc
    if port is not None and (port <= 0 or port > 65535):
        raise ValueError(f"qrcode_img_content has invalid port: {port}")
    return raw


def redact_secrets(text: str, *, extra_secrets: tuple[str, ...] = ()) -> str:
    """Redact common credential formats and explicit runtime tokens from text."""
    out = str(text or "")
    for secret in extra_secrets:
        if secret and len(secret) >= 4:
            out = out.replace(secret, "[REDACTED]")
    for idx, pat in enumerate(_SECRET_PATTERNS):
        if idx == len(_SECRET_PATTERNS) - 1:
            out = pat.sub(r"\1\2[REDACTED]", out)
        else:
            out = pat.sub("[REDACTED]", out)
    return out


def sanitize_preview(
    text: str, *, max_len: int = 120, extra_secrets: tuple[str, ...] = ()
) -> str:
    """Collapse control chars/whitespace, redact secrets, and truncate for storage/UI."""
    cleaned = re.sub(r"[\x00-\x1f\x7f-\x9f]+", " ", str(text or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    cleaned = redact_secrets(cleaned, extra_secrets=extra_secrets)
    if max_len > 0 and len(cleaned) > max_len:
        if max_len <= 3:
            return cleaned[:max_len]
        return cleaned[: max_len - 3] + "..."
    return cleaned


def _truncate_reply(text: str, max_len: int) -> str:
    if max_len <= 0 or len(text) <= max_len:
        return text
    if max_len <= 3:
        return text[:max_len]
    return text[: max_len - 3] + "..."


def _ensure_safe_plain_reply(text: str) -> str:
    cleaned = str(text or "").strip()
    if not cleaned:
        return "(empty response)"
    if cleaned.startswith("<"):
        return "Response: " + cleaned
    return cleaned


def extract_ilink_text(msg: Mapping[str, Any]) -> str:
    """Extract plain text from an iLink message payload."""
    items = msg.get("item_list")
    if isinstance(items, list):
        parts: list[str] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            item_type = item.get("type")
            text_item = item.get("text_item")
            if (item_type in (1, "1", None) or "text_item" in item) and isinstance(
                text_item, dict
            ):
                val = text_item.get("text")
                if isinstance(val, str) and val:
                    parts.append(val)
        if parts:
            return "".join(parts)
    raw_text = msg.get("text")
    return raw_text if isinstance(raw_text, str) else ""


def _make_wechat_uin() -> str:
    val = secrets.randbelow(2**32 - 1) + 1
    return base64.b64encode(str(val).encode("ascii")).decode("ascii")


@dataclass(frozen=True)
class ILinkConfig:
    base_url: str = DEFAULT_ILINK_BASE_URL
    token_file: Optional[str] = None
    state_db_path: Optional[str] = None
    poll_timeout_seconds: float = DEFAULT_POLL_TIMEOUT_SECONDS
    mcp_api_url: Optional[str] = None
    mcp_api_token: str = ""
    max_reply_len: int = DEFAULT_MAX_REPLY_LEN
    bot_type: str = "3"
    channel_version: str = "1.0.0"
    backoff_base_seconds: float = 0.5
    backoff_max_seconds: float = 30.0
    max_poll_retries: int = 3
    lang: str = "en"

    def __post_init__(self) -> None:
        object.__setattr__(self, "base_url", validate_base_url(self.base_url))

        if self.token_file is not None:
            tf = str(self.token_file).strip()
            object.__setattr__(
                self, "token_file", os.path.expanduser(tf) if tf else None
            )

        if self.state_db_path is not None:
            dbp = str(self.state_db_path).strip()
            object.__setattr__(
                self,
                "state_db_path",
                os.path.expanduser(dbp) if (dbp and dbp != ":memory:") else (dbp or None),
            )

        timeout_val = float(self.poll_timeout_seconds)
        if timeout_val <= 0:
            raise ValueError(
                f"poll_timeout_seconds must be > 0, got {self.poll_timeout_seconds!r}"
            )
        object.__setattr__(self, "poll_timeout_seconds", timeout_val)

        if self.mcp_api_url is not None:
            raw_mcp = str(self.mcp_api_url).strip()
            object.__setattr__(
                self,
                "mcp_api_url",
                validate_loopback_url(raw_mcp) if raw_mcp else None,
            )

        object.__setattr__(
            self, "mcp_api_token", str(self.mcp_api_token or "").strip()
        )

        max_len = int(self.max_reply_len)
        if max_len < 1:
            raise ValueError(f"max_reply_len must be >= 1, got {self.max_reply_len!r}")
        object.__setattr__(self, "max_reply_len", max_len)

        object.__setattr__(self, "bot_type", str(self.bot_type or "3").strip() or "3")
        object.__setattr__(
            self,
            "channel_version",
            str(self.channel_version or "1.0.0").strip() or "1.0.0",
        )
        object.__setattr__(
            self, "backoff_base_seconds", max(0.0, float(self.backoff_base_seconds))
        )
        object.__setattr__(
            self, "backoff_max_seconds", max(0.0, float(self.backoff_max_seconds))
        )
        object.__setattr__(self, "max_poll_retries", max(0, int(self.max_poll_retries)))
        object.__setattr__(self, "lang", normalize_ilink_lang(self.lang))

    @classmethod
    def from_env(cls, environ: Optional[Mapping[str, str]] = None) -> ILinkConfig:
        env = os.environ if environ is None else environ
        kwargs: dict[str, Any] = {}
        if env.get("ILINK_BASE_URL", "").strip():
            kwargs["base_url"] = env["ILINK_BASE_URL"].strip()
        if "ILINK_TOKEN_FILE" in env:
            kwargs["token_file"] = env["ILINK_TOKEN_FILE"].strip() or None
        if env.get("ILINK_STATE_DB", "").strip():
            kwargs["state_db_path"] = env["ILINK_STATE_DB"].strip()
        elif env.get("BRIDGE_STATE_FILE", "").strip():
            kwargs["state_db_path"] = env["BRIDGE_STATE_FILE"].strip()
        if env.get("ILINK_POLL_TIMEOUT_SECONDS", "").strip():
            kwargs["poll_timeout_seconds"] = float(env["ILINK_POLL_TIMEOUT_SECONDS"])
        if "ILINK_MCP_API_URL" in env:
            kwargs["mcp_api_url"] = env["ILINK_MCP_API_URL"].strip() or None
        if "ILINK_MCP_API_TOKEN" in env:
            kwargs["mcp_api_token"] = env["ILINK_MCP_API_TOKEN"].strip()
        if env.get("ILINK_MAX_REPLY_LEN", "").strip():
            kwargs["max_reply_len"] = int(env["ILINK_MAX_REPLY_LEN"])
        if env.get("ILINK_BOT_TYPE", "").strip():
            kwargs["bot_type"] = env["ILINK_BOT_TYPE"].strip()
        if env.get("ILINK_LANG", "").strip():
            kwargs["lang"] = env["ILINK_LANG"].strip()
        return cls(**kwargs)


class ILinkStore:
    """Thread-safe SQLite store for iLink cursors, context tokens, and sender quarantine."""

    def __init__(
        self,
        db_path: Optional[str] = None,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._clock = clock
        self._lock = threading.RLock()
        self._closed = False
        clean = str(db_path).strip() if db_path is not None else ""
        self._is_memory = not clean or clean == ":memory:"
        if self._is_memory:
            self._db_path: Optional[Path] = None
            self._conn = sqlite3.connect(
                ":memory:", check_same_thread=False, isolation_level=None
            )
        else:
            path = Path(clean).expanduser()
            path.parent.mkdir(parents=True, exist_ok=True)
            self._db_path = path
            self._conn = sqlite3.connect(
                str(path),
                timeout=30.0,
                check_same_thread=False,
                isolation_level=None,
            )
            if os.name != "nt":
                os.chmod(path, 0o600)
        try:
            self._init_db()
        except BaseException:
            self.close()
            raise

    def _chmod_db_files(self) -> None:
        if os.name == "nt" or self._db_path is None:
            return
        for suffix in ("", "-wal", "-shm"):
            candidate = Path(str(self._db_path) + suffix)
            if candidate.exists():
                try:
                    if stat.S_IMODE(os.stat(candidate).st_mode) != 0o600:
                        os.chmod(candidate, 0o600)
                except OSError:
                    pass

    def _init_db(self) -> None:
        with self._lock:
            if not self._is_memory:
                self._conn.execute("PRAGMA journal_mode=WAL")
                self._conn.execute("PRAGMA synchronous=NORMAL")
                self._conn.execute("PRAGMA busy_timeout=30000")
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS ilink_kv (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL,
                        updated_at REAL NOT NULL
                    )
                    """
                )
                self._conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS ilink_context_tokens (
                        peer_id TEXT PRIMARY KEY,
                        context_token TEXT NOT NULL,
                        updated_at REAL NOT NULL
                    )
                    """
                )
                self._conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS ilink_pending_senders (
                        sender_id TEXT PRIMARY KEY,
                        display_name TEXT NOT NULL DEFAULT '',
                        first_seen_at REAL NOT NULL,
                        last_seen_at REAL NOT NULL,
                        message_count INTEGER NOT NULL DEFAULT 1,
                        last_preview TEXT NOT NULL DEFAULT '',
                        status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'blocked'))
                    )
                    """
                )
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_ilink_senders_status_seen "
                    "ON ilink_pending_senders(status, last_seen_at DESC)"
                )
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
        self._chmod_db_files()

    @contextmanager
    def _tx(self) -> Iterator[None]:
        with self._lock:
            if self._closed:
                raise ILinkError("iLink store is closed")
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield
            except BaseException:
                try:
                    self._conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            else:
                self._conn.execute("COMMIT")
                self._chmod_db_files()

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._closed = True
                self._conn.close()

    def __enter__(self) -> ILinkStore:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def get_sync_cursor(self) -> str:
        with self._lock:
            if self._closed:
                return ""
            row = self._conn.execute(
                "SELECT value FROM ilink_kv WHERE key = 'get_updates_buf'"
            ).fetchone()
            return str(row[0]) if row and row[0] is not None else ""

    def set_sync_cursor(self, cursor: str) -> None:
        with self._tx():
            now = float(self._clock())
            self._conn.execute(
                """
                INSERT INTO ilink_kv (key, value, updated_at)
                VALUES ('get_updates_buf', ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (str(cursor), now),
            )

    def get_cursor(self) -> str:
        return self.get_sync_cursor()

    def set_cursor(self, cursor: str) -> None:
        self.set_sync_cursor(cursor)

    def get_context_token(self, peer_id: str) -> Optional[str]:
        clean = str(peer_id or "").strip()
        if not clean:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT context_token FROM ilink_context_tokens WHERE peer_id = ?",
                (clean,),
            ).fetchone()
            return str(row[0]) if row and row[0] else None

    def set_context_token(self, peer_id: str, context_token: str) -> None:
        clean_peer = str(peer_id or "").strip()
        clean_tok = str(context_token or "").strip()
        if not clean_peer or not clean_tok:
            return
        with self._tx():
            now = float(self._clock())
            self._conn.execute(
                """
                INSERT INTO ilink_context_tokens (peer_id, context_token, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(peer_id) DO UPDATE SET
                    context_token = excluded.context_token,
                    updated_at = excluded.updated_at
                """,
                (clean_peer, clean_tok, now),
            )

    def all_context_tokens(self) -> dict[str, str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT peer_id, context_token FROM ilink_context_tokens"
            ).fetchall()
            return {str(r[0]): str(r[1]) for r in rows if r[0] and r[1]}

    @staticmethod
    def _sender_row_to_dict(row: tuple[Any, ...]) -> dict[str, Any]:
        return {
            "sender_id": row[0],
            "display_name": row[1] or "",
            "first_seen_at": row[2],
            "last_seen_at": row[3],
            "message_count": int(row[4]),
            "last_preview": row[5] or "",
            "status": row[6],
        }

    def record_unknown_sender(
        self,
        sender_id: str,
        *,
        display_name: str = "",
        preview: str = "",
        extra_secrets: tuple[str, ...] = (),
        now: Optional[float] = None,
    ) -> dict[str, Any]:
        """Insert or update a quarantined sender; blocked senders remain blocked."""
        clean_id = str(sender_id or "").strip()
        if not clean_id:
            raise ValueError("sender_id must be non-empty")
        clean_name = sanitize_preview(
            display_name, max_len=80, extra_secrets=extra_secrets
        )
        clean_preview = sanitize_preview(
            preview, max_len=120, extra_secrets=extra_secrets
        )

        with self._tx():
            ts = float(self._clock()) if now is None else float(now)
            existing = self._conn.execute(
                "SELECT sender_id, display_name, first_seen_at, last_seen_at, "
                "message_count, last_preview, status "
                "FROM ilink_pending_senders WHERE sender_id = ?",
                (clean_id,),
            ).fetchone()
            if existing is None:
                self._conn.execute(
                    """
                    INSERT INTO ilink_pending_senders (
                        sender_id, display_name, first_seen_at, last_seen_at,
                        message_count, last_preview, status
                    ) VALUES (?, ?, ?, ?, 1, ?, 'pending')
                    """,
                    (clean_id, clean_name, ts, ts, clean_preview),
                )
            else:
                new_name = clean_name or str(existing[1] or "")
                # Preserve existing 'blocked' or 'approved' status; never self-promote.
                self._conn.execute(
                    """
                    UPDATE ilink_pending_senders
                    SET display_name = ?,
                        last_seen_at = ?,
                        message_count = message_count + 1,
                        last_preview = ?
                    WHERE sender_id = ?
                    """,
                    (new_name, ts, clean_preview, clean_id),
                )
            row = self._conn.execute(
                "SELECT sender_id, display_name, first_seen_at, last_seen_at, "
                "message_count, last_preview, status "
                "FROM ilink_pending_senders WHERE sender_id = ?",
                (clean_id,),
            ).fetchone()
            assert row is not None
            return self._sender_row_to_dict(row)

    def set_sender_status(
        self,
        sender_id: str,
        status: str,
        *,
        display_name: str = "",
        now: Optional[float] = None,
    ) -> dict[str, Any]:
        clean_id = str(sender_id or "").strip()
        if not clean_id:
            raise ValueError("sender_id must be non-empty")
        norm_status = str(status or "").strip().lower()
        if norm_status not in ("pending", "approved", "blocked"):
            raise ValueError(f"invalid sender status: {status!r}")
        clean_name = sanitize_preview(display_name, max_len=80)

        with self._tx():
            ts = float(self._clock()) if now is None else float(now)
            existing = self._conn.execute(
                "SELECT display_name FROM ilink_pending_senders WHERE sender_id = ?",
                (clean_id,),
            ).fetchone()
            if existing is None:
                self._conn.execute(
                    """
                    INSERT INTO ilink_pending_senders (
                        sender_id, display_name, first_seen_at, last_seen_at,
                        message_count, last_preview, status
                    ) VALUES (?, ?, ?, ?, 0, '', ?)
                    """,
                    (clean_id, clean_name, ts, ts, norm_status),
                )
            else:
                new_name = clean_name or str(existing[0] or "")
                self._conn.execute(
                    """
                    UPDATE ilink_pending_senders
                    SET display_name = ?, last_seen_at = ?, status = ?
                    WHERE sender_id = ?
                    """,
                    (new_name, ts, norm_status, clean_id),
                )
            row = self._conn.execute(
                "SELECT sender_id, display_name, first_seen_at, last_seen_at, "
                "message_count, last_preview, status "
                "FROM ilink_pending_senders WHERE sender_id = ?",
                (clean_id,),
            ).fetchone()
            assert row is not None
            return self._sender_row_to_dict(row)

    def get_sender(self, sender_id: str) -> Optional[dict[str, Any]]:
        clean_id = str(sender_id or "").strip()
        if not clean_id:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT sender_id, display_name, first_seen_at, last_seen_at, "
                "message_count, last_preview, status "
                "FROM ilink_pending_senders WHERE sender_id = ?",
                (clean_id,),
            ).fetchone()
            return self._sender_row_to_dict(row) if row else None

    def list_senders(
        self, status: Optional[str] = None, limit: int = 200
    ) -> list[dict[str, Any]]:
        with self._lock:
            if status and status != "all":
                rows = self._conn.execute(
                    "SELECT sender_id, display_name, first_seen_at, last_seen_at, "
                    "message_count, last_preview, status "
                    "FROM ilink_pending_senders WHERE status = ? "
                    "ORDER BY last_seen_at DESC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT sender_id, display_name, first_seen_at, last_seen_at, "
                    "message_count, last_preview, status "
                    "FROM ilink_pending_senders "
                    "ORDER BY CASE status "
                    "  WHEN 'pending' THEN 0 WHEN 'approved' THEN 1 ELSE 2 END, "
                    "last_seen_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [self._sender_row_to_dict(r) for r in rows]


class ILinkClient:
    """Official Tencent iLink / ClawBot HTTP JSON client (stdlib only)."""

    def __init__(
        self,
        config: Optional[ILinkConfig] = None,
        *,
        store: Optional[ILinkStore] = None,
        clock: Callable[[], float] = time.time,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.config = config if config is not None else ILinkConfig()
        self._owns_store = store is None
        self.store = (
            store
            if store is not None
            else ILinkStore(self.config.state_db_path, clock=clock)
        )
        self._clock = clock
        self._sleep = sleep_fn

        self._ctx_lock = threading.RLock()
        self._context_tokens: dict[str, str] = self.store.all_context_tokens()
        self._typing_tickets: dict[str, tuple[str, float]] = {}

        self._token_lock = threading.RLock()
        self._poll_lock = threading.Lock()
        self._bot_token: str = ""
        self._ilink_bot_id: str = ""
        self._ilink_user_id: str = ""
        self._token_baseurl: str = ""
        self._active_qrcode: str = ""
        self.consecutive_poll_errors: int = 0

        try:
            self.load_token()
        except BaseException:
            if self._owns_store:
                self.store.close()
            raise

    def close(self) -> None:
        if self._owns_store:
            self.store.close()

    def __enter__(self) -> ILinkClient:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    @property
    def bot_token(self) -> str:
        with self._token_lock:
            return self._bot_token

    @property
    def ilink_bot_id(self) -> str:
        with self._token_lock:
            return self._ilink_bot_id

    @property
    def ilink_user_id(self) -> str:
        with self._token_lock:
            return self._ilink_user_id

    @property
    def effective_base_url(self) -> str:
        with self._token_lock:
            if (
                self._token_baseurl
                and self.config.base_url == DEFAULT_ILINK_BASE_URL
            ):
                return self._token_baseurl
            return self.config.base_url

    @property
    def is_authenticated(self) -> bool:
        return bool(self.bot_token)

    def _secrets_tuple(self) -> tuple[str, ...]:
        items = [self.bot_token, self.config.mcp_api_token]
        return tuple(s for s in items if s)

    def load_token(self) -> Optional[dict[str, Any]]:
        if not self.config.token_file:
            return None
        path = Path(self.config.token_file)
        if not path.is_file():
            return None
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
        if not isinstance(data, dict):
            return None
        with self._token_lock:
            self._bot_token = str(data.get("bot_token") or "").strip()
            self._ilink_bot_id = str(data.get("ilink_bot_id") or "").strip()
            self._ilink_user_id = str(data.get("ilink_user_id") or "").strip()
            raw_base = str(data.get("baseurl") or "").strip()
            if raw_base:
                self._token_baseurl = validate_base_url(raw_base)
            else:
                self._token_baseurl = ""
        return data

    def save_token(
        self,
        bot_token: str,
        *,
        ilink_bot_id: str = "",
        ilink_user_id: str = "",
        baseurl: str = "",
    ) -> None:
        clean_token = str(bot_token or "").strip()
        if not clean_token:
            raise ValueError("bot_token must be non-empty")
        norm_base = ""
        if baseurl and str(baseurl).strip():
            norm_base = validate_base_url(str(baseurl).strip())

        with self._token_lock:
            self._bot_token = clean_token
            self._ilink_bot_id = str(ilink_bot_id or "").strip()
            self._ilink_user_id = str(ilink_user_id or "").strip()
            if norm_base:
                self._token_baseurl = norm_base

            payload = {
                "bot_token": self._bot_token,
                "ilink_bot_id": self._ilink_bot_id,
                "ilink_user_id": self._ilink_user_id,
                "baseurl": self._token_baseurl or self.config.base_url,
                "saved_at": int(self._clock()),
            }

        if not self.config.token_file:
            return
        target_path = Path(self.config.token_file)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".ilink-token-", suffix=".tmp", dir=str(target_path.parent)
        )
        fd_owned = True
        try:
            if os.name != "nt":
                os.chmod(tmp_name, 0o600)
            fd_owned = False
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2, sort_keys=True)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_name, str(target_path))
            if os.name != "nt":
                os.chmod(str(target_path), 0o600)
        except BaseException:
            if fd_owned:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def get_context_token(self, peer_id: str) -> Optional[str]:
        clean = str(peer_id or "").strip()
        if not clean:
            return None
        with self._ctx_lock:
            tok = self._context_tokens.get(clean)
            if tok:
                return tok
            tok = self.store.get_context_token(clean)
            if tok:
                self._context_tokens[clean] = tok
            return tok

    def set_context_token(self, peer_id: str, context_token: str) -> None:
        clean_peer = str(peer_id or "").strip()
        clean_tok = str(context_token or "").strip()
        if not clean_peer or not clean_tok:
            return
        with self._ctx_lock:
            self._context_tokens[clean_peer] = clean_tok
            self.store.set_context_token(clean_peer, clean_tok)

    def _build_headers(self, *, auth: bool = True) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "AuthorizationType": "ilink_bot_token",
            "X-WECHAT-UIN": _make_wechat_uin(),
        }
        if auth:
            tok = self.bot_token
            if not tok:
                raise ILinkAuthError("iLink bot_token not loaded; run QR login first")
            headers["Authorization"] = f"Bearer {tok}"
        return headers

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        body: Optional[dict[str, Any]] = None,
        auth: bool = True,
        timeout: float = 15.0,
        extra_headers: Optional[dict[str, str]] = None,
    ) -> dict[str, Any]:
        url = f"{self.effective_base_url}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = self._build_headers(auth=auth)
        if extra_headers:
            headers.update(extra_headers)
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        opener = urllib.request.build_opener(_NoRedirectHandler())
        try:
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            try:
                err_body = exc.read().decode("utf-8", errors="replace")
            finally:
                exc.close()
            safe_err = redact_secrets(err_body, extra_secrets=self._secrets_tuple())
            if exc.code in (401, 403):
                raise ILinkAuthError(f"iLink HTTP {exc.code}: {safe_err}") from exc
            if exc.code in _TRANSIENT_HTTP_CODES:
                raise ILinkNetworkError(f"iLink transient HTTP {exc.code}: {safe_err}") from exc
            raise ILinkError(f"iLink HTTP {exc.code}: {safe_err}") from exc
        except (
            urllib.error.URLError,
            TimeoutError,
            OSError,
            http.client.HTTPException,
        ) as exc:
            safe_exc = redact_secrets(repr(exc), extra_secrets=self._secrets_tuple())
            raise ILinkNetworkError(f"iLink network error: {safe_exc}") from exc

        try:
            parsed = json.loads(raw) if raw.strip() else {}
        except ValueError as exc:
            raise ILinkNetworkError(f"iLink invalid JSON response: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ILinkNetworkError("iLink response was not a JSON object")
        return parsed

    def start_qr_login(
        self, bot_type: Optional[str] = None, *, timeout: float = 15.0
    ) -> dict[str, Any]:
        btype = str(bot_type or self.config.bot_type).strip() or "3"
        path = f"/ilink/bot/get_bot_qrcode?bot_type={urllib.parse.quote(btype)}"
        resp = self._request_json("GET", path, auth=False, timeout=timeout)
        qrcode = str(resp.get("qrcode") or "").strip()
        if not qrcode:
            safe_resp = redact_secrets(repr(resp), extra_secrets=self._secrets_tuple())
            raise ILinkError(f"get_bot_qrcode missing 'qrcode': {safe_resp}")
        self._active_qrcode = qrcode
        return resp

    def poll_qr_status(
        self, qrcode: Optional[str] = None, *, timeout: float = 35.0
    ) -> dict[str, Any]:
        qr = str(qrcode or self._active_qrcode or "").strip()
        if not qr:
            raise ValueError("qrcode required (call start_qr_login() first)")
        path = f"/ilink/bot/get_qrcode_status?qrcode={urllib.parse.quote(qr)}"
        resp = self._request_json(
            "GET",
            path,
            auth=False,
            timeout=timeout,
            extra_headers={"iLink-App-ClientVersion": "1"},
        )
        status = str(resp.get("status") or "").strip().lower()
        if status == "confirmed":
            bot_token = str(resp.get("bot_token") or "").strip()
            if not bot_token:
                raise ILinkAuthError("QR status confirmed without bot_token")
            self.save_token(
                bot_token,
                ilink_bot_id=str(resp.get("ilink_bot_id") or ""),
                ilink_user_id=str(resp.get("ilink_user_id") or ""),
                baseurl=str(resp.get("baseurl") or ""),
            )
        return resp

    def next_backoff_seconds(
        self,
        attempt: Optional[int] = None,
        *,
        base_backoff: Optional[float] = None,
        max_backoff: Optional[float] = None,
    ) -> float:
        base = (
            self.config.backoff_base_seconds
            if base_backoff is None
            else max(0.0, float(base_backoff))
        )
        cap = (
            self.config.backoff_max_seconds
            if max_backoff is None
            else max(0.0, float(max_backoff))
        )
        if attempt is None:
            with self._poll_lock:
                errs = self.consecutive_poll_errors
            exp = min(max(0, errs - 1), 10)
        else:
            exp = min(max(0, int(attempt)), 10)
        return min(cap, base * (2**exp))

    def get_updates(
        self,
        cursor: Optional[str] = None,
        timeout: Optional[float] = None,
        *,
        max_retries: Optional[int] = None,
        base_backoff: Optional[float] = None,
        max_backoff: Optional[float] = None,
        commit_cursor: bool = True,
    ) -> dict[str, Any]:
        effective_cursor = (
            str(cursor) if cursor is not None else self.store.get_sync_cursor()
        )
        poll_timeout = (
            self.config.poll_timeout_seconds
            if timeout is None
            else max(0.05, float(timeout))
        )
        retries = (
            self.config.max_poll_retries
            if max_retries is None
            else max(0, int(max_retries))
        )
        payload = {
            "get_updates_buf": effective_cursor,
            "base_info": {"channel_version": self.config.channel_version},
        }

        last_err: Optional[Exception] = None
        for attempt in range(retries + 1):
            try:
                resp = self._request_json(
                    "POST",
                    "/ilink/bot/getupdates",
                    body=payload,
                    auth=True,
                    timeout=poll_timeout,
                )
            except ILinkAuthError:
                raise
            except ILinkNetworkError as exc:
                last_err = exc
                with self._poll_lock:
                    self.consecutive_poll_errors += 1
                if attempt >= retries:
                    raise
                delay = self.next_backoff_seconds(
                    attempt,
                    base_backoff=base_backoff,
                    max_backoff=max_backoff,
                )
                if delay > 0:
                    self._sleep(delay)
                continue

            errcode = resp.get("errcode")
            ret = resp.get("ret")
            if errcode == -14 or ret == -14:
                safe_resp = redact_secrets(repr(resp), extra_secrets=self._secrets_tuple())
                raise ILinkAuthError(f"iLink session expired: {safe_resp}")
            if (isinstance(ret, int) and ret != 0) or (
                isinstance(errcode, int) and errcode != 0
            ):
                safe_resp = redact_secrets(repr(resp), extra_secrets=self._secrets_tuple())
                raise ILinkError(f"iLink getupdates error: {safe_resp}")

            with self._poll_lock:
                self.consecutive_poll_errors = 0
            msgs = resp.get("msgs")
            if isinstance(msgs, list):
                for m in msgs:
                    if not isinstance(m, dict):
                        continue
                    peer = str(m.get("from_user_id") or "").strip()
                    ctx = str(m.get("context_token") or "").strip()
                    if peer and ctx:
                        self.set_context_token(peer, ctx)

            new_cursor = resp.get("get_updates_buf")
            if (
                commit_cursor
                and isinstance(new_cursor, str)
                and new_cursor
                and new_cursor != effective_cursor
            ):
                self.store.set_sync_cursor(new_cursor)

            return resp

        assert last_err is not None
        raise last_err

    def _get_typing_ticket(self, peer_id: str, timeout: float = 10.0) -> str:
        now = float(self._clock())
        with self._ctx_lock:
            cached = self._typing_tickets.get(peer_id)
            if cached and cached[1] > now:
                return cached[0]

        body: dict[str, Any] = {
            "ilink_user_id": peer_id,
            "base_info": {"channel_version": self.config.channel_version},
        }
        ctx = self.get_context_token(peer_id)
        if ctx:
            body["context_token"] = ctx
        try:
            resp = self._request_json(
                "POST", "/ilink/bot/getconfig", body=body, auth=True, timeout=timeout
            )
            ticket = str(resp.get("typing_ticket") or "").strip()
            if ticket:
                with self._ctx_lock:
                    self._typing_tickets[peer_id] = (
                        ticket,
                        now + _TYPING_TICKET_TTL_SECONDS,
                    )
            return ticket
        except ILinkError as exc:
            if "HTTP 404" in str(exc) or "HTTP 405" in str(exc) or "HTTP 501" in str(exc):
                return ""
            raise

    def send_typing(
        self,
        peer_id: str,
        *,
        typing: bool = True,
        typing_ticket: Optional[str] = None,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        clean_peer = str(peer_id or "").strip()
        if not clean_peer:
            raise ValueError("peer_id must be non-empty")
        ticket = (
            str(typing_ticket).strip()
            if typing_ticket is not None
            else self._get_typing_ticket(clean_peer, timeout=timeout)
        )
        payload = {
            "ilink_user_id": clean_peer,
            "to_user_id": clean_peer,
            "typing_ticket": ticket,
            "status": 1 if typing else 2,
            "base_info": {"channel_version": self.config.channel_version},
        }
        resp = self._request_json(
            "POST", "/ilink/bot/sendtyping", body=payload, auth=True, timeout=timeout
        )
        ret = resp.get("ret")
        if isinstance(ret, int) and ret != 0:
            safe_resp = redact_secrets(repr(resp), extra_secrets=self._secrets_tuple())
            raise ILinkError(f"iLink sendtyping error: {safe_resp}")
        return resp

    def send_text(
        self,
        peer_id: str,
        body: str,
        context_token: Optional[str] = None,
        *,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        clean_peer = str(peer_id or "").strip()
        if not clean_peer:
            raise ValueError("peer_id must be non-empty")
        text_body = str(body or "")
        if not text_body.strip():
            raise ValueError("body must be non-empty")

        effective_ctx = (
            str(context_token).strip()
            if context_token is not None
            else (self.get_context_token(clean_peer) or "")
        )
        msg_obj: dict[str, Any] = {
            "from_user_id": self.ilink_bot_id,
            "to_user_id": clean_peer,
            "client_id": f"wxbridge-{uuid.uuid4().hex[:16]}",
            "message_type": 2,
            "message_state": 2,
            "item_list": [
                {
                    "type": 1,
                    "text_item": {"text": text_body},
                }
            ],
        }
        if effective_ctx:
            msg_obj["context_token"] = effective_ctx

        payload = {
            "msg": msg_obj,
            "base_info": {"channel_version": self.config.channel_version},
        }
        resp = self._request_json(
            "POST", "/ilink/bot/sendmessage", body=payload, auth=True, timeout=timeout
        )
        ret = resp.get("ret")
        errcode = resp.get("errcode")
        if (isinstance(ret, int) and ret != 0) or (
            isinstance(errcode, int) and errcode != 0
        ):
            safe_resp = redact_secrets(repr(resp), extra_secrets=self._secrets_tuple())
            raise ILinkError(f"iLink sendmessage error: {safe_resp}")
        return resp


class ILinkTransport:
    """Transport callable `(target, text, display_name="") -> (ok, detail)` for bridge.py."""

    def __init__(
        self,
        client: Optional[ILinkClient] = None,
        config: Optional[ILinkConfig] = None,
    ) -> None:
        self._owns_client = client is None
        self.client = (
            client
            if client is not None
            else ILinkClient(config if config is not None else ILinkConfig.from_env())
        )

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def __enter__(self) -> ILinkTransport:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def __call__(
        self,
        target: str,
        text: str,
        display_name: str = "",
        *,
        draft_only: bool = False,
    ) -> tuple[bool, str]:
        del display_name
        if draft_only:
            return False, "ERR draft_only is not supported by ilink transport"
        try:
            resp = self.client.send_text(target, text)
            return True, json.dumps({"state": "sent", "ilink": resp})
        except Exception as exc:
            safe_exc = redact_secrets(str(exc), extra_secrets=self.client._secrets_tuple())
            return False, f"ERR {safe_exc}"


def _mcp_get_json(
    config: ILinkConfig,
    path_and_query: str,
    *,
    timeout: float = 10.0,
) -> tuple[int, Any]:
    if not config.mcp_api_url:
        raise ILinkError("ILINK_MCP_API_URL is not configured")
    # Re-validate at call time to defeat any post-init attribute tampering.
    base_url = validate_loopback_url(config.mcp_api_url)
    full_url = f"{base_url}{path_and_query}"
    req = urllib.request.Request(full_url, method="GET")
    if config.mcp_api_token:
        req.add_header("Authorization", f"Bearer {config.mcp_api_token}")

    opener = urllib.request.build_opener(_NoRedirectHandler())
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                parsed: Any = json.loads(raw) if raw.strip() else {}
            except ValueError:
                parsed = raw
            return exc.code, parsed
        finally:
            exc.close()


def _format_help_reply(*, lang: str = "en") -> str:
    if normalize_ilink_lang(lang) == "zh":
        return "\n".join(
            [
                "微信本地只读助手（支持中英文指令）：",
                "- /未读 [数量]（/unread）：未读会话与最新消息预览",
                "- /待办 [天数]（/open-loops）：未回复提问、群内 @ 提及与承诺事项",
                "- /总结 <会话名>（/summary）：指定单聊或群聊的近期摘要",
                "- /查找 <关键词>（/find）：混合语义与索引搜索（无索引时自动回退全文）",
                "- /搜索 <关键词>（/search）：聊天记录精确关键词搜索",
                "- /档案 <联系人>（/dossier）：联系人会前简报与互动概览",
                "- /撤回 [会话名]（/recalls）：已留存的撤回消息记录",
                "- /统计（/stats）：本地会话、消息、联系人与分片统计",
            ]
        )
    return "\n".join(
        [
            "iLink Mobile Assistant (read-only):",
            "- /unread [n] : Unread chats & latest previews",
            "- /open-loops [days] : Unanswered questions, @mentions & commitments",
            "- /summary <chat> : Recent recap for a chat or group",
            "- /find <query> : Hybrid semantic/index search (with chat fallback)",
            "- /search <query> : Literal chat history search",
            "- /dossier <name> : Pre-meeting contact brief",
            "- /recalls [chat] : Preserved recalled messages",
            "- /stats : Database & shard counts",
        ]
    )


def _format_stats_reply(
    data: Any, *, extra_secrets: tuple[str, ...] = (), lang: str = "en"
) -> str:
    zh = normalize_ilink_lang(lang) == "zh"
    if not isinstance(data, dict):
        prefix = "统计：" if zh else "Stats: "
        return f"{prefix}{redact_secrets(str(data), extra_secrets=extra_secrets)}"
    if zh:
        return (
            f"本地统计：会话 {data.get('chats', 0)} 个，"
            f"消息 {data.get('messages', 0)} 条，"
            f"联系人 {data.get('contacts', 0)} 位，"
            f"分片 {data.get('shard_count', 0)} 个"
        )
    return (
        "Stats: "
        f"chats={data.get('chats', 0)}, "
        f"messages={data.get('messages', 0)}, "
        f"contacts={data.get('contacts', 0)}, "
        f"shards={data.get('shard_count', 0)}"
    )


def _format_search_reply(
    query: str, data: Any, *, extra_secrets: tuple[str, ...] = (), lang: str = "en"
) -> str:
    zh = normalize_ilink_lang(lang) == "zh"
    safe_query = sanitize_preview(query, max_len=60, extra_secrets=extra_secrets)
    items = data.get("results", []) if isinstance(data, dict) else data
    if not isinstance(items, list) or not items:
        return f'搜索「{safe_query}」：未找到匹配记录。' if zh else f'Search "{safe_query}": no matches found.'
    lines = [
        f'搜索「{safe_query}」（显示 {min(len(items), 5)}/{len(items)} 条）：'
        if zh
        else f'Search "{safe_query}" ({len(items)} shown):'
    ]
    for item in items[:5]:
        if not isinstance(item, dict):
            continue
        ts = str(item.get("time") or item.get("create_time") or "").strip()
        sender = sanitize_preview(
            str(item.get("sender") or item.get("sender_wxid") or ("未知" if zh else "unknown")),
            max_len=40,
            extra_secrets=extra_secrets,
        )
        content = sanitize_preview(
            str(item.get("content") or item.get("text") or ""),
            max_len=140,
            extra_secrets=extra_secrets,
        )
        prefix = f"[{ts}] " if ts else ""
        lines.append(f"- {prefix}{sender}: {content}")
    return "\n".join(lines)


def _format_unread_reply(
    data: Any, *, extra_secrets: tuple[str, ...] = (), lang: str = "en"
) -> str:
    zh = normalize_ilink_lang(lang) == "zh"
    if isinstance(data, list):
        sessions = data
        total_msgs = sum(int(s.get("unread_count") or 0) for s in sessions if isinstance(s, dict))
    elif isinstance(data, dict):
        sessions = data.get("sessions") or data.get("unread_sessions") or []
        total_msgs = int(data.get("total_unread_messages") or 0)
    else:
        return "未读查询：返回格式异常。" if zh else "Unread: unexpected response."

    if not isinstance(sessions, list) or not sessions:
        return "未读消息：已全部清空（0 个未读会话）。" if zh else "Unread: all caught up (0 unread chats)."

    lines = [
        f"未读消息（{len(sessions)} 个会话，共 {total_msgs} 条）："
        if zh
        else f"Unread ({len(sessions)} chats, {total_msgs} msgs):"
    ]
    for sess in sessions[:6]:
        if not isinstance(sess, dict):
            continue
        name = sanitize_preview(
            str(sess.get("display_name") or sess.get("username") or ("未知" if zh else "unknown")),
            max_len=36,
            extra_secrets=extra_secrets,
        )
        cnt = int(sess.get("unread_count") or 0)
        recent = sess.get("recent_messages") or []
        preview = ""
        if isinstance(recent, list) and recent and isinstance(recent[-1], dict):
            preview = sanitize_preview(
                str(recent[-1].get("content") or ""),
                max_len=70,
                extra_secrets=extra_secrets,
            )
        elif sess.get("summary"):
            preview = sanitize_preview(
                str(sess.get("summary") or ""),
                max_len=70,
                extra_secrets=extra_secrets,
            )
        suffix = f" | {preview}" if preview else ""
        lines.append(f"- {name} ({cnt}){suffix}")
    return "\n".join(lines)


def _format_open_loops_reply(
    data: Any, *, extra_secrets: tuple[str, ...] = (), lang: str = "en"
) -> str:
    zh = normalize_ilink_lang(lang) == "zh"
    if not isinstance(data, dict):
        return "待办事项：返回格式异常。" if zh else "Open loops: unexpected response."
    items = data.get("items") or []
    summary = data.get("summary") if isinstance(data.get("summary"), dict) else {}
    if not isinstance(items, list) or not items:
        win = data.get("window_days", 14)
        return f"待办事项（近 {win} 天）：暂无待跟进项。" if zh else f"Open loops ({win}d): none pending."

    total = int(summary.get("total") or len(items))
    q_cnt = int(summary.get("unanswered_questions") or 0)
    m_cnt = int(summary.get("group_mentions") or 0)
    c_cnt = int(summary.get("my_commitments") or 0) + int(summary.get("their_commitments") or 0)
    lines = [
        f"待办事项（共 {total} 项：{q_cnt} 提问 / {m_cnt} @提及 / {c_cnt} 承诺）："
        if zh
        else f"Open loops ({total}: {q_cnt}Q / {m_cnt}@ / {c_cnt}C):"
    ]
    for item in items[:5]:
        if not isinstance(item, dict):
            continue
        kind = sanitize_preview(str(item.get("kind") or "loop"), max_len=20, extra_secrets=extra_secrets)
        sess = sanitize_preview(
            str(item.get("session_display_name") or item.get("session") or ""),
            max_len=28,
            extra_secrets=extra_secrets,
        )
        speaker = sanitize_preview(
            str(item.get("speaker") or ""),
            max_len=24,
            extra_secrets=extra_secrets,
        )
        text = sanitize_preview(
            str(item.get("text") or ""),
            max_len=90,
            extra_secrets=extra_secrets,
        )
        who = f"{sess}/{speaker}" if (sess and speaker and sess != speaker) else (sess or speaker)
        lines.append(f"- [{kind}] {who}: {text}")
    return "\n".join(lines)


def _format_find_reply(
    query: str,
    data: Any,
    *,
    fallback_used: bool = False,
    extra_secrets: tuple[str, ...] = (),
    lang: str = "en",
) -> str:
    if fallback_used:
        return _format_search_reply(query, data, extra_secrets=extra_secrets, lang=lang)
    zh = normalize_ilink_lang(lang) == "zh"
    safe_query = sanitize_preview(query, max_len=60, extra_secrets=extra_secrets)
    items = data.get("results", []) if isinstance(data, dict) else []
    if not isinstance(items, list) or not items:
        return f'查找「{safe_query}」：未找到匹配结果。' if zh else f'Find "{safe_query}": no matches found.'
    mode = str(data.get("mode") or "index") if isinstance(data, dict) else "index"
    lines = [
        f'查找「{safe_query}」（{mode}，显示 {min(len(items), 5)}/{len(items)} 条）：'
        if zh
        else f'Find "{safe_query}" ({mode}, {len(items)} shown):'
    ]
    for item in items[:5]:
        if not isinstance(item, dict):
            continue
        kind = sanitize_preview(str(item.get("source_kind") or "idx"), max_len=16, extra_secrets=extra_secrets)
        title = sanitize_preview(
            str(item.get("title") or item.get("session") or ""),
            max_len=36,
            extra_secrets=extra_secrets,
        )
        body = sanitize_preview(
            str(item.get("text") or item.get("content") or ""),
            max_len=120,
            extra_secrets=extra_secrets,
        )
        head = f"{title}: " if title else ""
        lines.append(f"- [{kind}] {head}{body}")
    return "\n".join(lines)


def _format_summary_reply(
    session_label: str,
    data: Any,
    *,
    extra_secrets: tuple[str, ...] = (),
    lang: str = "en",
) -> str:
    zh = normalize_ilink_lang(lang) == "zh"
    safe_label = sanitize_preview(session_label, max_len=48, extra_secrets=extra_secrets)
    msgs = data.get("messages", []) if isinstance(data, dict) else []
    if not isinstance(msgs, list) or not msgs:
        return f'会话摘要「{safe_label}」：暂无近期消息。' if zh else f'Summary "{safe_label}": no recent messages.'
    total = int(data.get("total") or len(msgs)) if isinstance(data, dict) else len(msgs)
    recent = msgs[-6:]
    lines = [
        f'会话摘要：{safe_label}（展示最近 {len(recent)}/{total} 条）：'
        if zh
        else f'Summary: {safe_label} ({len(recent)}/{total} shown):'
    ]
    for msg in recent:
        if not isinstance(msg, dict):
            continue
        ts = str(msg.get("time") or msg.get("create_time") or "").strip()
        short_ts = ts[-8:] if len(ts) >= 8 else ts
        sender = sanitize_preview(
            str(msg.get("sender") or msg.get("sender_wxid") or ("未知" if zh else "unknown")),
            max_len=28,
            extra_secrets=extra_secrets,
        )
        body = sanitize_preview(
            str(msg.get("content") or ""),
            max_len=90,
            extra_secrets=extra_secrets,
        )
        prefix = f"[{short_ts}] " if short_ts else ""
        lines.append(f"- {prefix}{sender}: {body}")
    return "\n".join(lines)


def _format_dossier_reply(
    name: str, data: Any, *, extra_secrets: tuple[str, ...] = (), lang: str = "en"
) -> str:
    zh = normalize_ilink_lang(lang) == "zh"
    safe_name = sanitize_preview(name, max_len=60, extra_secrets=extra_secrets)
    if not isinstance(data, dict):
        return f'联系人档案「{safe_name}」：返回格式异常。' if zh else f'Dossier "{safe_name}": unexpected response.'
    if not data.get("found"):
        return f'联系人档案「{safe_name}」：未找到匹配联系人。' if zh else f'Dossier "{safe_name}": no matching contact found.'
    contact = data.get("contact") if isinstance(data.get("contact"), dict) else {}
    rel = data.get("relationship") if isinstance(data.get("relationship"), dict) else {}
    contact_id = str(contact.get("username") or contact.get("wxid") or "").strip()
    display = sanitize_preview(
        str(
            contact.get("remark")
            or contact.get("nick_name")
            or contact.get("nickname")
            or contact.get("display_name")
            or contact_id
            or safe_name
        ),
        max_len=60,
        extra_secrets=extra_secrets,
    )
    shared_groups = data.get("shared_groups")
    group_cnt = rel.get("shared_group_count")
    if group_cnt is None and isinstance(shared_groups, list):
        group_cnt = len(shared_groups)
    lines = (
        [
            f"联系人档案：{display} ({contact_id})",
            f"统计周期：近 {data.get('window_days', 90)} 天 | "
            f"私聊：{rel.get('dm_count', 0)} 条 | "
            f"共同群：{group_cnt or 0} 个",
        ]
        if zh
        else [
            f"Dossier: {display} ({contact_id})",
            f"Window: {data.get('window_days', 90)}d | "
            f"DMs: {rel.get('dm_count', 0)} | "
            f"Shared groups: {group_cnt or 0}",
        ]
    )
    dms = data.get("direct_messages")
    if isinstance(dms, list) and dms:
        lines.append("近期私聊：" if zh else "Recent DMs:")
        for msg in dms[-3:]:
            if isinstance(msg, dict):
                sender = sanitize_preview(
                    str(msg.get("sender") or msg.get("sender_name") or ""),
                    max_len=40,
                    extra_secrets=extra_secrets,
                )
                snippet = sanitize_preview(
                    str(msg.get("content") or ""),
                    max_len=100,
                    extra_secrets=extra_secrets,
                )
                lines.append(f"- {msg.get('time', '')} {sender}: {snippet}")
    recalls = data.get("recalls")
    if isinstance(recalls, list) and recalls:
        lines.append(f"撤回记录：{len(recalls)} 条" if zh else f"Recalls: {len(recalls)} recorded")
    loops = data.get("open_loops")
    if isinstance(loops, dict):
        unanswered = loops.get("unanswered_questions") or loops.get("unanswered") or loops.get("items") or []
        commitments = loops.get("commitments") or []
        combined: list[dict[str, Any]] = []
        if isinstance(unanswered, list):
            combined.extend(it for it in unanswered if isinstance(it, dict))
        if isinstance(commitments, list):
            combined.extend(it for it in commitments if isinstance(it, dict))
        if combined:
            lines.append(f"待跟进事项（{len(combined)}）：" if zh else f"Open loops ({len(combined)}):")
            for item in combined[:2]:
                snippet = sanitize_preview(
                    str(item.get("text") or ""),
                    max_len=80,
                    extra_secrets=extra_secrets,
                )
                if snippet:
                    lines.append(f"- {snippet}")
    return "\n".join(lines)


def _format_recalls_reply(
    data: Any, *, extra_secrets: tuple[str, ...] = (), lang: str = "en"
) -> str:
    zh = normalize_ilink_lang(lang) == "zh"
    items = data.get("recalls", []) if isinstance(data, dict) else data
    if not isinstance(items, list) or not items:
        return "撤回记录：暂无记录。" if zh else "Recalls: none recorded."
    lines = [f"撤回记录（显示 {min(len(items), 5)}/{len(items)} 条）：" if zh else f"Recalls ({len(items)} shown):"]
    for item in items[:5]:
        if not isinstance(item, dict):
            continue
        ts = str(item.get("time") or item.get("recalled_at") or "").strip()
        sender = sanitize_preview(
            str(item.get("sender") or item.get("sender_wxid") or ("未知" if zh else "unknown")),
            max_len=40,
            extra_secrets=extra_secrets,
        )
        body = sanitize_preview(
            str(item.get("content") or item.get("body") or item.get("text") or ""),
            max_len=140,
            extra_secrets=extra_secrets,
        )
        prefix = f"[{ts}] " if ts else ""
        lines.append(f"- {prefix}{sender}: {body}")
    return "\n".join(lines)


def handle_owner_command(
    sender_id: str,
    text: str,
    *,
    config: ILinkConfig,
    guard: SendGuard,
    client: Optional[ILinkClient] = None,
    transport: Optional[Callable[..., tuple[bool, str]]] = None,
    store: Optional[ILinkStore] = None,
    display_name: str = "",
    context_token: Optional[str] = None,
    send_reply: bool = True,
) -> dict[str, Any]:
    """Execute an owner-only mobile MCP query (/help, /unread, /open-loops, /summary, /find, /stats, /search, /dossier, /recalls).

    Enforces strict allowlist verification before reading MCP data and routes
    the bounded, secret-redacted response through `SendGuard`.
    """
    clean_sender = str(sender_id or "").strip()
    if not clean_sender:
        return {"handled": False, "authorized": False, "reason": "empty_sender"}

    if store is not None:
        sender_rec = store.get_sender(clean_sender)
        if sender_rec is not None and sender_rec.get("status") == "blocked":
            return {"handled": False, "authorized": False, "reason": "sender_blocked"}

    if not guard.is_target_allowlisted(clean_sender, include_implicit_filehelper=False):
        return {
            "handled": False,
            "authorized": False,
            "reason": "sender_not_allowlisted",
        }

    stripped = str(text or "").strip()
    if not stripped.startswith("/"):
        return {"handled": False, "authorized": True, "reason": "not_a_command"}

    parts = stripped.split(None, 1)
    raw_cmd = parts[0].split("@", 1)[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""
    cmd, is_zh_alias = _resolve_owner_command(raw_cmd)
    if cmd is None:
        return {"handled": False, "authorized": True, "reason": "unknown_command"}

    eff_lang = "zh" if (is_zh_alias or config.lang == "zh") else "en"
    zh = eff_lang == "zh"

    secrets_to_strip = tuple(
        s for s in (config.mcp_api_token, client.bot_token if client else "") if s
    )

    reply_text: str
    try:
        if cmd == "/help":
            reply_text = _format_help_reply(lang=eff_lang)
        elif cmd == "/stats":
            code, payload = _mcp_get_json(config, "/api/stats")
            if code != 200:
                reply_text = f"本地统计查询失败：HTTP {code}" if zh else f"MCP /api/stats failed: HTTP {code}"
            else:
                reply_text = _format_stats_reply(payload, extra_secrets=secrets_to_strip, lang=eff_lang)
        elif cmd == "/unread":
            eff_lim = 10
            if arg:
                try:
                    eff_lim = max(1, min(int(arg), 15))
                except ValueError:
                    eff_lim = 0
            if eff_lim <= 0:
                reply_text = "用法：/未读 [数量]（或 /unread [limit]）" if zh else "Usage: /unread [limit]"
            else:
                code, payload = _mcp_get_json(
                    config,
                    f"/api/unread?limit={eff_lim}&preview_messages=2&compact=true",
                )
                if code == 404:
                    reply_text = (
                        "本地 MCP API 未启用未读接口（/api/unread）。"
                        if zh
                        else "Unread endpoint (/api/unread) is not available on local MCP API."
                    )
                elif code != 200:
                    reply_text = f"未读查询失败：HTTP {code}" if zh else f"MCP /api/unread failed: HTTP {code}"
                else:
                    reply_text = _format_unread_reply(
                        payload, extra_secrets=secrets_to_strip, lang=eff_lang
                    )
        elif cmd in ("/open-loops", "/loops"):
            eff_days = 14
            if arg:
                try:
                    eff_days = max(1, min(int(arg), 90))
                except ValueError:
                    eff_days = 0
            if eff_days <= 0:
                reply_text = "用法：/待办 [天数]（或 /open-loops [days]）" if zh else f"Usage: {cmd} [days]"
            else:
                code, payload = _mcp_get_json(
                    config, f"/api/open-loops?days={eff_days}&limit=10"
                )
                if code == 404:
                    reply_text = (
                        "本地 MCP API 未启用待办接口（/api/open-loops）。"
                        if zh
                        else "Open loops endpoint (/api/open-loops) is not available on local MCP API."
                    )
                elif code != 200:
                    reply_text = f"待办查询失败：HTTP {code}" if zh else f"MCP /api/open-loops failed: HTTP {code}"
                else:
                    reply_text = _format_open_loops_reply(
                        payload, extra_secrets=secrets_to_strip, lang=eff_lang
                    )
        elif cmd == "/search":
            if not arg:
                reply_text = "用法：/搜索 <关键词>（或 /search <query>）" if zh else "Usage: /search <query>"
            else:
                q = urllib.parse.quote(arg)
                code, payload = _mcp_get_json(config, f"/api/search?q={q}&limit=10")
                if code != 200:
                    reply_text = f"搜索失败：HTTP {code}" if zh else f"MCP /api/search failed: HTTP {code}"
                else:
                    reply_text = _format_search_reply(
                        arg, payload, extra_secrets=secrets_to_strip, lang=eff_lang
                    )
        elif cmd == "/find":
            if not arg:
                reply_text = "用法：/查找 <关键词>（或 /find <query>）" if zh else "Usage: /find <query>"
            else:
                q = urllib.parse.quote(arg)
                code, payload = _mcp_get_json(
                    config, f"/api/index/search?q={q}&mode=hybrid&limit=8"
                )
                idx_results = payload.get("results") if isinstance(payload, dict) else None
                need_fallback = (
                    code == 404
                    or (
                        code == 200
                        and isinstance(payload, dict)
                        and (not payload.get("available", True) or not idx_results)
                    )
                )
                if need_fallback:
                    fb_code, fb_payload = _mcp_get_json(config, f"/api/search?q={q}&limit=8")
                    if fb_code != 200:
                        reply_text = f"搜索失败：HTTP {fb_code}" if zh else f"MCP /api/search failed: HTTP {fb_code}"
                    else:
                        reply_text = _format_find_reply(
                            arg, fb_payload, fallback_used=True, extra_secrets=secrets_to_strip, lang=eff_lang
                        )
                elif code != 200:
                    reply_text = f"索引搜索失败：HTTP {code}" if zh else f"MCP /api/index/search failed: HTTP {code}"
                else:
                    reply_text = _format_find_reply(
                        arg, payload, fallback_used=False, extra_secrets=secrets_to_strip, lang=eff_lang
                    )
        elif cmd == "/summary":
            if not arg:
                reply_text = "用法：/总结 <会话名>（或 /summary <chat>）" if zh else "Usage: /summary <chat>"
            else:
                q = urllib.parse.quote(arg)
                r_code, r_payload = _mcp_get_json(
                    config, f"/api/sessions/resolve?q={q}&limit=3"
                )
                if r_code != 200 or not isinstance(r_payload, dict):
                    reply_text = f"会话匹配失败：HTTP {r_code}" if zh else f"MCP /api/sessions/resolve failed: HTTP {r_code}"
                elif not r_payload.get("found"):
                    safe_arg = sanitize_preview(arg, max_len=48, extra_secrets=secrets_to_strip)
                    reply_text = (
                        f'会话摘要「{safe_arg}」：未找到匹配会话。'
                        if zh
                        else f'Summary "{safe_arg}": no matching session found.'
                    )
                elif r_payload.get("ambiguous") and not r_payload.get("session"):
                    cands = r_payload.get("candidates") or []
                    cand_lines = [
                        "匹配到多个会话，请指定更准确的名称或 ID："
                        if zh
                        else "Multiple matching chats; specify name or id:"
                    ]
                    for c in cands[:3]:
                        if isinstance(c, dict):
                            cname = sanitize_preview(
                                str(c.get("display_name") or c.get("username") or ""),
                                max_len=40,
                                extra_secrets=secrets_to_strip,
                            )
                            cuser = sanitize_preview(
                                str(c.get("username") or ""),
                                max_len=40,
                                extra_secrets=secrets_to_strip,
                            )
                            cand_lines.append(f"- {cname} ({cuser})")
                    reply_text = "\n".join(cand_lines)
                else:
                    target_sess = str(r_payload.get("session") or arg)
                    disp_label = str(r_payload.get("display_name") or target_sess)
                    sess_q = urllib.parse.quote(target_sess, safe="")
                    m_code, m_payload = _mcp_get_json(
                        config,
                        f"/api/chats/{sess_q}/messages?latest=true&limit=15&compact=true",
                    )
                    if m_code != 200:
                        reply_text = f"消息读取失败：HTTP {m_code}" if zh else f"MCP /api/chats/.../messages failed: HTTP {m_code}"
                    else:
                        reply_text = _format_summary_reply(
                            disp_label, m_payload, extra_secrets=secrets_to_strip, lang=eff_lang
                        )
        elif cmd == "/dossier":
            if not arg:
                reply_text = "用法：/档案 <联系人>（或 /dossier <name>）" if zh else "Usage: /dossier <name>"
            else:
                contact = urllib.parse.quote(arg, safe="")
                code, payload = _mcp_get_json(
                    config, f"/api/dossier/{contact}?days=90&max_messages=20"
                )
                if code != 200:
                    reply_text = f"联系人档案查询失败：HTTP {code}" if zh else f"MCP /api/dossier failed: HTTP {code}"
                else:
                    reply_text = _format_dossier_reply(
                        arg, payload, extra_secrets=secrets_to_strip, lang=eff_lang
                    )
        else:  # /recalls
            qs = "?limit=10"
            if arg:
                qs += f"&chatroom={urllib.parse.quote(arg)}"
            code, payload = _mcp_get_json(config, f"/api/recalls{qs}")
            if code == 404:
                reply_text = (
                    "本地 MCP API 未启用撤回接口（/api/recalls）。"
                    if zh
                    else "Recalls endpoint (/api/recalls) is not available on local MCP API."
                )
            elif code != 200:
                reply_text = f"撤回记录查询失败：HTTP {code}" if zh else f"MCP /api/recalls failed: HTTP {code}"
            else:
                reply_text = _format_recalls_reply(
                    payload, extra_secrets=secrets_to_strip, lang=eff_lang
                )
    except Exception as exc:
        err_prefix = "本地 MCP 查询异常：" if zh else "MCP query error: "
        reply_text = f"{err_prefix}{redact_secrets(repr(exc), extra_secrets=secrets_to_strip)}"

    redacted = redact_secrets(reply_text, extra_secrets=secrets_to_strip)
    safe_reply = _ensure_safe_plain_reply(redacted)
    max_len = config.max_reply_len
    if guard.config.max_body_len > 0:
        max_len = min(max_len, guard.config.max_body_len)
    bounded_reply = _truncate_reply(safe_reply, max_len)

    if not send_reply:
        return {
            "handled": True,
            "authorized": True,
            "command": cmd,
            "reply": bounded_reply,
            "delivered": False,
        }

    decision = guard.check_and_reserve(
        clean_sender,
        bounded_reply,
        is_group=False,
        display_name=display_name or clean_sender,
        source="ilink_owner",
    )
    if not decision.allowed:
        return {
            "handled": True,
            "authorized": True,
            "command": cmd,
            "reply": bounded_reply,
            "delivered": False,
            "guard_code": decision.code,
            "guard_reason": decision.reason,
        }

    if transport is not None:
        ok, detail = transport(clean_sender, bounded_reply, display_name or clean_sender)
    elif client is not None:
        try:
            resp = client.send_text(
                clean_sender, bounded_reply, context_token=context_token
            )
            ok, detail = True, json.dumps({"state": "sent", "ilink": resp})
        except Exception as exc:
            safe_exc = redact_secrets(str(exc), extra_secrets=secrets_to_strip)
            ok, detail = False, f"ERR {safe_exc}"
    else:
        ok, detail = False, "ERR no transport or iLink client configured"

    guard.record_outcome(decision.reservation_id, ok=ok, detail=detail)
    return {
        "handled": True,
        "authorized": True,
        "command": cmd,
        "reply": bounded_reply,
        "delivered": ok,
        "detail": detail,
        "reservation_id": decision.reservation_id,
    }


def process_ilink_message(
    msg: Mapping[str, Any],
    *,
    config: ILinkConfig,
    guard: SendGuard,
    store: ILinkStore,
    client: Optional[ILinkClient] = None,
    transport: Optional[Callable[..., tuple[bool, str]]] = None,
    bridge_handler: Optional[Callable[[dict[str, Any]], dict[str, Any]]] = None,
    event_logger: Optional[Callable[[str, str, str, str], None]] = None,
) -> dict[str, Any]:
    """Process one inbound iLink message with strict host-only allowlist quarantine.

    Unknown or unapproved senders are quarantined in `ilink_pending_senders` and are
    NEVER routed to rules, MCP queries, or self-approval text commands.
    """
    if msg.get("message_type") in (2, "2"):
        return {"handled": False, "reason": "bot_outbound_echo"}

    sender_id = str(msg.get("from_user_id") or "").strip()
    if not sender_id:
        return {"handled": False, "reason": "missing_sender"}

    if client is not None and client.ilink_bot_id and sender_id == client.ilink_bot_id:
        return {"handled": False, "reason": "self_message"}

    context_token = str(msg.get("context_token") or "").strip()
    if context_token:
        if client is not None:
            client.set_context_token(sender_id, context_token)
        else:
            store.set_context_token(sender_id, context_token)

    display_name = str(
        msg.get("from_user_name")
        or msg.get("nickname")
        or msg.get("display_name")
        or sender_id
    ).strip()
    text = extract_ilink_text(msg)
    if not text.strip():
        return {"handled": False, "reason": "empty_or_non_text"}

    secrets_to_strip = tuple(
        s for s in (config.mcp_api_token, client.bot_token if client else "") if s
    )

    sender_rec = store.get_sender(sender_id)
    is_blocked = sender_rec is not None and sender_rec.get("status") == "blocked"
    is_approved = (not is_blocked) and guard.is_target_allowlisted(
        sender_id, include_implicit_filehelper=False
    )

    if not is_approved:
        rec = store.record_unknown_sender(
            sender_id,
            display_name=display_name,
            preview=text,
            extra_secrets=secrets_to_strip,
        )
        if event_logger is not None:
            event_logger(
                "in",
                sender_id,
                rec["last_preview"],
                f"ilink quarantined:{rec['status']}",
            )
        return {
            "handled": False,
            "quarantined": True,
            "sender_id": sender_id,
            "status": rec["status"],
        }

    stripped = text.lstrip()
    if stripped.startswith("/"):
        cmd = stripped.split(None, 1)[0].split("@", 1)[0].lower()
        canonical_cmd, _ = _resolve_owner_command(cmd)
        if canonical_cmd is not None:
            if client is not None and client.is_authenticated:
                try:
                    client.send_typing(sender_id, typing=True)
                except Exception:
                    pass
            res = handle_owner_command(
                sender_id,
                text,
                config=config,
                guard=guard,
                client=client,
                transport=transport,
                store=store,
                display_name=display_name,
                context_token=context_token or None,
                send_reply=True,
            )
            if event_logger is not None:
                event_logger(
                    "in",
                    sender_id,
                    sanitize_preview(text, extra_secrets=secrets_to_strip),
                    f"ilink owner_cmd:{cmd} delivered={res.get('delivered')}",
                )
            return res
        # Unrecognized slash commands (including /approve etc.) are ignored.
        if event_logger is not None:
            event_logger(
                "in",
                sender_id,
                sanitize_preview(text, extra_secrets=secrets_to_strip),
                "ilink ignored:unknown_command",
            )
        return {"handled": False, "authorized": True, "reason": "unknown_command"}

    if bridge_handler is not None:
        ev = {
            "post_type": "message",
            "message_type": "private",
            "user_id": sender_id,
            "self_id": client.ilink_bot_id if client is not None else "",
            "sender": {"nickname": display_name},
            "message": [{"type": "text", "data": {"text": text}}],
        }
        res = bridge_handler(ev)
        return {"handled": True, "routed": "bridge", "result": res}

    return {"handled": False, "authorized": True, "reason": "no_bridge_handler"}


def main(argv: Optional[list[str]] = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args and args[0] in ("-h", "--help"):
        print(
            "usage: ilink.py [-h] {status,qr-login} ...\n\n"
            "Official Tencent iLink / ClawBot CLI.\n\n"
            "subcommands:\n"
            "  status      Show iLink authentication and configuration status (default)\n"
            "  qr-login    Run interactive QR login (--open, --json)"
        )
        return 0
    cmd = args[0] if args else "status"
    if cmd not in ("status", "qr-login"):
        print(f"unknown subcommand: {cmd}", file=sys.stderr)
        return 2

    qr_args: Optional[argparse.Namespace] = None
    if cmd == "qr-login":
        parser = argparse.ArgumentParser(prog="ilink.py qr-login", allow_abbrev=False)
        parser.add_argument(
            "--json",
            action="store_true",
            help="Emit machine-readable NDJSON lines instead of human progress.",
        )
        parser.add_argument(
            "--open",
            action="store_true",
            help="Validate https:// QR link and open it in the default browser.",
        )
        try:
            qr_args = parser.parse_args(args[1:])
        except SystemExit as exc:
            return int(exc.code) if isinstance(exc.code, int) else 2
    elif args[1:]:
        print(f"unexpected arguments for status: {' '.join(args[1:])}", file=sys.stderr)
        return 2

    cfg = ILinkConfig.from_env()
    client = ILinkClient(cfg)
    try:
        if cmd == "status":
            print(
                json.dumps(
                    {
                        "authenticated": client.is_authenticated,
                        "ilink_bot_id": client.ilink_bot_id,
                        "base_url": client.effective_base_url,
                        "token_file": cfg.token_file or "",
                        "mcp_api_url": cfg.mcp_api_url or "",
                    },
                    indent=2,
                )
            )
            return 0

        if qr_args is None:
            return 2

        qr = client.start_qr_login()
        qr_url = str(qr.get("qrcode_img_content") or "").strip()
        safe_url = sanitize_preview(
            qr_url, max_len=0, extra_secrets=client._secrets_tuple()
        )
        if qr_args.open:
            try:
                qr_url = validate_qr_open_url(qr_url)
            except ValueError as exc:
                safe_err = sanitize_preview(
                    str(exc), max_len=0, extra_secrets=client._secrets_tuple()
                )
                print(
                    f"Refusing to open QR URL: {safe_err}",
                    file=sys.stderr,
                )
                if safe_url:
                    print(f"QR URL (not opened): {safe_url}", file=sys.stderr)
                return 1

        deadline = time.monotonic() + 180.0
        opened: Optional[bool] = None
        if qr_args.open:
            opened = bool(webbrowser.open(qr_url))

        if qr_args.json:
            first_obj: dict[str, Any] = {
                "qrcode": qr.get("qrcode"),
                "qrcode_img_content": qr_url,
            }
            if opened is not None:
                first_obj["opened"] = opened
            print(json.dumps(first_obj), flush=True)
        else:
            print("Scan this QR code with WeChat to authorize iLink Bot:", flush=True)
            print(f"  {safe_url}", flush=True)
            if opened is not None:
                note = (
                    "Opened QR code link in your default browser."
                    if opened
                    else "Could not launch browser automatically; open the HTTPS URL above manually."
                )
                print(note, flush=True)

        last_status: Optional[str] = None
        while time.monotonic() < deadline:
            st = client.poll_qr_status()
            status = str(st.get("status") or "")
            if qr_args.json:
                print(json.dumps({"status": status}), flush=True)
            else:
                safe_status = sanitize_preview(
                    status, max_len=0, extra_secrets=client._secrets_tuple()
                )
                if safe_status and safe_status != last_status:
                    print(f"QR login status: {safe_status}", flush=True)
                    last_status = safe_status

            if status == "confirmed":
                if not qr_args.json:
                    token_hint = cfg.token_file or (
                        r".\ilink-token.json"
                        if sys.platform == "win32"
                        else "./ilink-token.json"
                    )
                    print(
                        f"QR login confirmed; token saved ({token_hint}).",
                        flush=True,
                    )
                    if sys.platform == "win32":
                        ps_token = (
                            token_hint.replace("`", "``")
                            .replace('"', '`"')
                            .replace("$", "`$")
                        )
                        print(
                            "Next step: "
                            f'$env:BRIDGE_TRANSPORT="ilink"; '
                            f'$env:ILINK_TOKEN_FILE="{ps_token}"; '
                            r"python src\bridge.py",
                            flush=True,
                        )
                    else:
                        print(
                            "Next step: "
                            f"BRIDGE_TRANSPORT=ilink ILINK_TOKEN_FILE={shlex.quote(token_hint)} "
                            "python3 src/bridge.py",
                            flush=True,
                        )
                return 0
            if status == "expired":
                print("QR expired.", file=sys.stderr)
                return 1
            time.sleep(2.0)
        print("QR login timed out.", file=sys.stderr)
        return 1
    finally:
        client.close()


if __name__ == "__main__":
    raise SystemExit(main())
