"""Stateful outbound send guardrail for WeChat automation.

Stdlib-only Python 3.9+ module providing allowlists, group/XML filtering,
sliding-window rate limits and quotas, duplicate/broadcast suppression,
quiet hours, circuit breaker pause/resume, human-in-the-loop approvals,
and humanized reply-delay calculation backed by SQLite.
"""
from __future__ import annotations

import hashlib
import math
import os
import random
import re
import sqlite3
import stat
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Optional

_APPROVAL_MODES = ("off", "non_allowlist", "all")
_QUIET_HOURS_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*$")
_STALE_RESERVATION_SECONDS = 120.0


def _parse_bool(value: Any, *, name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        norm = value.strip().lower()
        if norm in ("1", "true", "yes", "on"):
            return True
        if norm in ("0", "false", "no", "off"):
            return False
    raise ValueError(f"invalid boolean for {name}: {value!r}")


def _parse_targets(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        parts = [part.strip() for part in value.split(",")]
        return tuple(p for p in parts if p)
    if isinstance(value, (list, tuple, set)):
        out: list[str] = []
        for item in value:
            s = str(item).strip()
            if s:
                out.append(s)
        return tuple(out)
    raise ValueError(f"invalid target list: {value!r}")


def parse_quiet_hours(spec: Optional[str]) -> Optional[tuple[int, int]]:
    """Parse 'HH:MM-HH:MM' into (start_minute_of_day, end_minute_of_day)."""
    if spec is None:
        return None
    text = spec.strip()
    if not text:
        return None
    m = _QUIET_HOURS_RE.match(text)
    if not m:
        raise ValueError(f"invalid quiet_hours {spec!r}: expected 'HH:MM-HH:MM'")
    sh, sm, eh, em = (int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4)))
    if not (0 <= sh <= 23 and 0 <= sm <= 59 and 0 <= eh <= 23 and 0 <= em <= 59):
        raise ValueError(f"invalid quiet_hours time range {spec!r}")
    return (sh * 60 + sm, eh * 60 + em)


def normalize_body(body: str) -> str:
    """Normalize body text for duplicate/broadcast hash matching."""
    return re.sub(r"\s+", " ", body.strip()).lower()


def hash_body(body: str) -> str:
    return hashlib.sha256(normalize_body(body).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class GuardConfig:
    allowed_targets: tuple[str, ...] = ("filehelper",)
    require_allowlist: bool = True
    blocked_targets: tuple[str, ...] = ()
    allow_groups: bool = False
    max_body_len: int = 500
    block_xml_payloads: bool = True
    min_target_interval: float = 10.0
    min_global_interval: float = 3.0
    max_per_minute: int = 3
    max_per_hour: int = 25
    max_per_day: int = 120
    dedupe_window_seconds: float = 300.0
    max_identical_targets_in_window: int = 2
    quiet_hours: Optional[str] = None
    quiet_hours_exempt_self: bool = True
    circuit_breaker_threshold: int = 2
    approval_mode: str = "off"
    reply_delay_min: float = 2.0
    reply_delay_max: float = 6.0
    reply_chars_per_sec: float = 12.0
    reply_delay_cap: float = 10.0
    state_file: Optional[str] = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "allowed_targets", _parse_targets(self.allowed_targets))
        object.__setattr__(self, "blocked_targets", _parse_targets(self.blocked_targets))
        mode = (self.approval_mode or "off").strip().lower()
        if mode not in _APPROVAL_MODES:
            raise ValueError(
                f"invalid approval_mode {self.approval_mode!r}: expected one of {_APPROVAL_MODES}"
            )
        object.__setattr__(self, "approval_mode", mode)

        if self.quiet_hours is not None:
            qh = self.quiet_hours.strip()
            if not qh:
                object.__setattr__(self, "quiet_hours", None)
            else:
                parse_quiet_hours(qh)
                object.__setattr__(self, "quiet_hours", qh)

        if self.state_file is not None:
            sf = str(self.state_file).strip()
            object.__setattr__(self, "state_file", sf if sf else None)

    @classmethod
    def from_env(cls, environ: Optional[Mapping[str, str]] = None) -> GuardConfig:
        env = os.environ if environ is None else environ
        kwargs: dict[str, Any] = {}

        if "ALLOWED_TARGETS" in env:
            kwargs["allowed_targets"] = _parse_targets(env["ALLOWED_TARGETS"])
        if "REQUIRE_ALLOWLIST" in env and env["REQUIRE_ALLOWLIST"].strip() != "":
            kwargs["require_allowlist"] = _parse_bool(
                env["REQUIRE_ALLOWLIST"], name="REQUIRE_ALLOWLIST"
            )
        if "BLOCKED_TARGETS" in env:
            kwargs["blocked_targets"] = _parse_targets(env["BLOCKED_TARGETS"])
        if "ALLOW_GROUPS" in env and env["ALLOW_GROUPS"].strip() != "":
            kwargs["allow_groups"] = _parse_bool(env["ALLOW_GROUPS"], name="ALLOW_GROUPS")
        if "MAX_REPLY_LEN" in env and env["MAX_REPLY_LEN"].strip() != "":
            kwargs["max_body_len"] = int(env["MAX_REPLY_LEN"])
        if "BLOCK_XML_PAYLOADS" in env and env["BLOCK_XML_PAYLOADS"].strip() != "":
            kwargs["block_xml_payloads"] = _parse_bool(
                env["BLOCK_XML_PAYLOADS"], name="BLOCK_XML_PAYLOADS"
            )
        if "MIN_INTERVAL" in env and env["MIN_INTERVAL"].strip() != "":
            kwargs["min_target_interval"] = float(env["MIN_INTERVAL"])
        if "MIN_GLOBAL_INTERVAL" in env and env["MIN_GLOBAL_INTERVAL"].strip() != "":
            kwargs["min_global_interval"] = float(env["MIN_GLOBAL_INTERVAL"])
        if "MAX_PER_MINUTE" in env and env["MAX_PER_MINUTE"].strip() != "":
            kwargs["max_per_minute"] = int(env["MAX_PER_MINUTE"])
        if "MAX_PER_HOUR" in env and env["MAX_PER_HOUR"].strip() != "":
            kwargs["max_per_hour"] = int(env["MAX_PER_HOUR"])
        if "MAX_PER_DAY" in env and env["MAX_PER_DAY"].strip() != "":
            kwargs["max_per_day"] = int(env["MAX_PER_DAY"])
        if "DEDUPE_WINDOW_SECONDS" in env and env["DEDUPE_WINDOW_SECONDS"].strip() != "":
            kwargs["dedupe_window_seconds"] = float(env["DEDUPE_WINDOW_SECONDS"])
        if "MAX_IDENTICAL_TARGETS" in env and env["MAX_IDENTICAL_TARGETS"].strip() != "":
            kwargs["max_identical_targets_in_window"] = int(env["MAX_IDENTICAL_TARGETS"])
        if "QUIET_HOURS" in env:
            kwargs["quiet_hours"] = env["QUIET_HOURS"].strip() or None
        if "QUIET_HOURS_EXEMPT_SELF" in env and env["QUIET_HOURS_EXEMPT_SELF"].strip() != "":
            kwargs["quiet_hours_exempt_self"] = _parse_bool(
                env["QUIET_HOURS_EXEMPT_SELF"], name="QUIET_HOURS_EXEMPT_SELF"
            )
        if "CIRCUIT_BREAKER_THRESHOLD" in env and env["CIRCUIT_BREAKER_THRESHOLD"].strip() != "":
            kwargs["circuit_breaker_threshold"] = int(env["CIRCUIT_BREAKER_THRESHOLD"])
        if "APPROVAL_MODE" in env and env["APPROVAL_MODE"].strip() != "":
            kwargs["approval_mode"] = env["APPROVAL_MODE"].strip()
        if "REPLY_DELAY_MIN" in env and env["REPLY_DELAY_MIN"].strip() != "":
            kwargs["reply_delay_min"] = float(env["REPLY_DELAY_MIN"])
        if "REPLY_DELAY_MAX" in env and env["REPLY_DELAY_MAX"].strip() != "":
            kwargs["reply_delay_max"] = float(env["REPLY_DELAY_MAX"])
        if "REPLY_CHARS_PER_SEC" in env and env["REPLY_CHARS_PER_SEC"].strip() != "":
            kwargs["reply_chars_per_sec"] = float(env["REPLY_CHARS_PER_SEC"])
        if "REPLY_DELAY_CAP" in env and env["REPLY_DELAY_CAP"].strip() != "":
            kwargs["reply_delay_cap"] = float(env["REPLY_DELAY_CAP"])
        if "BRIDGE_STATE_FILE" in env:
            kwargs["state_file"] = env["BRIDGE_STATE_FILE"].strip() or None

        return cls(**kwargs)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> GuardConfig:
        valid_fields = {f.name for f in fields(cls)}
        bool_fields = {
            "require_allowlist",
            "allow_groups",
            "block_xml_payloads",
            "quiet_hours_exempt_self",
        }
        int_fields = {
            "max_body_len",
            "max_per_minute",
            "max_per_hour",
            "max_per_day",
            "max_identical_targets_in_window",
            "circuit_breaker_threshold",
        }
        float_fields = {
            "min_target_interval",
            "min_global_interval",
            "dedupe_window_seconds",
            "reply_delay_min",
            "reply_delay_max",
            "reply_chars_per_sec",
            "reply_delay_cap",
        }

        kwargs: dict[str, Any] = {}
        for key, raw in data.items():
            if key not in valid_fields or raw is None:
                continue
            if key in ("allowed_targets", "blocked_targets"):
                kwargs[key] = _parse_targets(raw)
            elif key in bool_fields:
                kwargs[key] = _parse_bool(raw, name=key)
            elif key in int_fields:
                kwargs[key] = int(raw)
            elif key in float_fields:
                kwargs[key] = float(raw)
            elif key == "quiet_hours":
                kwargs[key] = str(raw).strip() or None
            elif key == "approval_mode":
                kwargs[key] = str(raw).strip()
            elif key == "state_file":
                kwargs[key] = str(raw).strip() or None
        return cls(**kwargs)


@dataclass(frozen=True)
class GuardDecision:
    allowed: bool
    action: str
    code: str
    reason: str
    reservation_id: Optional[str] = None
    retry_after: float = 0.0
    approval_id: Optional[str] = None


class SendGuard:
    """Thread-safe, SQLite-backed send gatekeeper."""

    def __init__(
        self,
        config: Optional[GuardConfig] = None,
        *,
        clock: Callable[[], float] = time.time,
        local_time_fn: Callable[[float], time.struct_time] = time.localtime,
        rng: Optional[random.Random] = None,
    ) -> None:
        self.config = config if config is not None else GuardConfig()
        self._clock = clock
        self._local_time_fn = local_time_fn
        self._rng = rng if rng is not None else random.Random()
        self._lock = threading.RLock()
        self._closed = False
        self._quiet_span = parse_quiet_hours(self.config.quiet_hours)

        state_file = self.config.state_file
        self._is_memory = state_file is None or state_file == ":memory:"
        if self._is_memory:
            self._db_path: Optional[Path] = None
            self._conn = sqlite3.connect(
                ":memory:", check_same_thread=False, isolation_level=None
            )
        else:
            path = Path(state_file).expanduser()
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
                    CREATE TABLE IF NOT EXISTS guard_state (
                        id INTEGER PRIMARY KEY CHECK (id = 1),
                        paused INTEGER NOT NULL DEFAULT 0,
                        paused_reason TEXT,
                        consecutive_failures INTEGER NOT NULL DEFAULT 0,
                        last_failure_at REAL,
                        last_sent_at REAL
                    )
                    """
                )
                self._conn.execute(
                    "INSERT OR IGNORE INTO guard_state (id, paused, consecutive_failures) VALUES (1, 0, 0)"
                )
                self._conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS send_log (
                        id TEXT PRIMARY KEY,
                        target TEXT NOT NULL,
                        body_hash TEXT NOT NULL,
                        state TEXT NOT NULL,
                        source TEXT NOT NULL,
                        created_at REAL NOT NULL,
                        completed_at REAL,
                        detail TEXT
                    )
                    """
                )
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_send_log_state_created ON send_log(state, created_at)"
                )
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_send_log_target_created ON send_log(target, created_at)"
                )
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_send_log_hash_created ON send_log(body_hash, created_at)"
                )
                self._conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS approvals (
                        id TEXT PRIMARY KEY,
                        target TEXT NOT NULL,
                        display_name TEXT,
                        body TEXT NOT NULL,
                        source TEXT NOT NULL,
                        reason TEXT NOT NULL,
                        status TEXT NOT NULL,
                        created_at REAL NOT NULL,
                        resolved_at REAL
                    )
                    """
                )
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_approvals_status_created ON approvals(status, created_at)"
                )
                self._conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS target_overrides (
                        target TEXT PRIMARY KEY,
                        status TEXT NOT NULL CHECK (status IN ('allowed', 'blocked')),
                        updated_at REAL NOT NULL
                    )
                    """
                )
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

        self._chmod_db_files()

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._closed = True
                self._conn.close()

    def __enter__(self) -> SendGuard:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    @contextmanager
    def _tx(self) -> Iterator[None]:
        with self._lock:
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

    def _effective_allowlist(
        self, *, include_implicit_filehelper: bool = True
    ) -> tuple[set[str], set[str]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT target, status FROM target_overrides"
            ).fetchall()
        dyn_allowed = {str(r[0]) for r in rows if r[0] and r[1] == "allowed"}
        dyn_blocked = {str(r[0]) for r in rows if r[0] and r[1] == "blocked"}
        blocked = ({t for t in self.config.blocked_targets if t} - dyn_allowed) | dyn_blocked
        allowed = set(self.config.allowed_targets) | dyn_allowed
        if include_implicit_filehelper:
            allowed |= {"filehelper"}
        allowed -= blocked
        return allowed, blocked

    def _set_target_override(self, target: str, status: str) -> bool:
        clean = target.strip() if isinstance(target, str) else ""
        if not clean:
            return False
        with self._tx():
            now = float(self._clock())
            self._conn.execute(
                """
                INSERT INTO target_overrides (target, status, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(target) DO UPDATE SET status = excluded.status, updated_at = excluded.updated_at
                """,
                (clean, status, now),
            )
        return True

    def allow_target(self, target: str) -> bool:
        """Persistently add a target to the dynamic allowlist."""
        return self._set_target_override(target, "allowed")

    def block_target(self, target: str) -> bool:
        """Persistently add a target to the dynamic blocklist."""
        return self._set_target_override(target, "blocked")

    def is_target_allowlisted(
        self, target: str, *, include_implicit_filehelper: bool = True
    ) -> bool:
        """Check whether target is allowed (and not blocked) under the allowlist."""
        clean = target.strip() if isinstance(target, str) else ""
        if not clean:
            return False
        allowed, blocked = self._effective_allowlist(
            include_implicit_filehelper=include_implicit_filehelper
        )
        return clean not in blocked and clean in allowed

    def _local_midnight_epoch(self, now: float) -> float:
        lt = self._local_time_fn(now)
        elapsed = lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec
        guess = float(math.floor(now) - elapsed)
        g_lt = self._local_time_fn(guess)
        # Adjust at most 1 hour for DST transitions if local_time_fn reflects them.
        if (g_lt.tm_year, g_lt.tm_mon, g_lt.tm_mday) < (lt.tm_year, lt.tm_mon, lt.tm_mday) and g_lt.tm_hour == 23:
            guess += 3600.0
        elif (g_lt.tm_year, g_lt.tm_mon, g_lt.tm_mday) == (lt.tm_year, lt.tm_mon, lt.tm_mday) and g_lt.tm_hour == 1:
            guess -= 3600.0
        return guess

    def _check_quiet_hours(self, now: float, target: str) -> Optional[GuardDecision]:
        if self._quiet_span is None:
            return None
        if self.config.quiet_hours_exempt_self and target == "filehelper":
            return None
        start_min, end_min = self._quiet_span
        if start_min == end_min:
            return None

        lt = self._local_time_fn(now)
        now_secs = lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec
        start_secs = start_min * 60
        end_secs = end_min * 60

        in_quiet = False
        retry_after = 0.0
        if start_min < end_min:
            if start_secs <= now_secs < end_secs:
                in_quiet = True
                retry_after = float(end_secs - now_secs)
        else:
            if now_secs >= start_secs or now_secs < end_secs:
                in_quiet = True
                if now_secs < end_secs:
                    retry_after = float(end_secs - now_secs)
                else:
                    retry_after = float(86400 - now_secs + end_secs)

        if in_quiet:
            return GuardDecision(
                allowed=False,
                action="deny",
                code="quiet_hours",
                reason=f"quiet hours active ({self.config.quiet_hours})",
                retry_after=retry_after,
            )
        return None

    def _expire_stale_reservations(self, now: float) -> None:
        cutoff = now - _STALE_RESERVATION_SECONDS
        self._conn.execute(
            "UPDATE send_log SET state = 'expired', completed_at = ? "
            "WHERE state = 'reserved' AND created_at < ?",
            (now, cutoff),
        )

    def _validate_body(self, body: Any) -> Optional[GuardDecision]:
        if not isinstance(body, str) or not body.strip():
            return GuardDecision(
                allowed=False,
                action="deny",
                code="content_blocked",
                reason="message body must be non-empty",
            )
        if self.config.max_body_len >= 0 and len(body) > self.config.max_body_len:
            return GuardDecision(
                allowed=False,
                action="deny",
                code="content_blocked",
                reason=f"body length {len(body)} exceeds max_body_len={self.config.max_body_len}",
            )
        if self.config.block_xml_payloads:
            stripped_lower = body.strip().lower()
            if stripped_lower == "[image]" or stripped_lower.startswith(
                ("<msg", "<?xml", "<sysmsg", "<")
            ):
                return GuardDecision(
                    allowed=False,
                    action="deny",
                    code="content_blocked",
                    reason="XML or non-plain-text payload blocked",
                )
        return None

    def _insert_approval(
        self,
        *,
        target: str,
        display_name: str,
        body: str,
        source: str,
        reason: str,
        now: float,
    ) -> str:
        approval_id = uuid.uuid4().hex
        self._conn.execute(
            """
            INSERT INTO approvals (id, target, display_name, body, source, reason, status, created_at, resolved_at)
            VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, NULL)
            """,
            (approval_id, target, display_name or None, body, source, reason, now),
        )
        return approval_id

    def check_and_reserve(
        self,
        target: str,
        body: str,
        *,
        is_group: bool = False,
        display_name: str = "",
        source: str = "auto",
        bypass_approval: bool = False,
    ) -> GuardDecision:
        clean_target = target.strip() if isinstance(target, str) else ""

        with self._tx():
            now = float(self._clock())
            self._expire_stale_reservations(now)

            # 1. Paused check
            row = self._conn.execute(
                "SELECT paused, paused_reason FROM guard_state WHERE id = 1"
            ).fetchone()
            if row and row[0]:
                return GuardDecision(
                    allowed=False,
                    action="deny",
                    code="queue_paused",
                    reason=row[1] or "send queue is paused",
                )

            # 2. Target non-empty / group check / blocklist check
            if not clean_target:
                return GuardDecision(
                    allowed=False,
                    action="deny",
                    code="invalid_target",
                    reason="target is empty",
                )

            if (is_group or clean_target.endswith("@chatroom")) and not self.config.allow_groups:
                return GuardDecision(
                    allowed=False,
                    action="deny",
                    code="group_disabled",
                    reason="group targets are disabled",
                )

            effective_allowlist, blocked = self._effective_allowlist()
            if clean_target in blocked:
                return GuardDecision(
                    allowed=False,
                    action="deny",
                    code="target_blocked",
                    reason=f"target {clean_target!r} is in blocked_targets",
                )

            # 3. Body validation
            body_err = self._validate_body(body)
            if body_err is not None:
                return body_err

            # 4. Approval / Allowlist check
            if not bypass_approval:
                if self.config.approval_mode == "all":
                    reason = "approval_mode=all requires manual approval"
                    appr_id = self._insert_approval(
                        target=clean_target,
                        display_name=display_name,
                        body=body,
                        source=source,
                        reason=reason,
                        now=now,
                    )
                    return GuardDecision(
                        allowed=False,
                        action="require_approval",
                        code="approval_required",
                        reason=reason,
                        approval_id=appr_id,
                    )

                if clean_target not in effective_allowlist:
                    if self.config.approval_mode == "non_allowlist":
                        reason = f"target {clean_target!r} requires manual approval"
                        appr_id = self._insert_approval(
                            target=clean_target,
                            display_name=display_name,
                            body=body,
                            source=source,
                            reason=reason,
                            now=now,
                        )
                        return GuardDecision(
                            allowed=False,
                            action="require_approval",
                            code="approval_required",
                            reason=reason,
                            approval_id=appr_id,
                        )
                    if self.config.require_allowlist:
                        return GuardDecision(
                            allowed=False,
                            action="deny",
                            code="target_not_allowlisted",
                            reason=f"target {clean_target!r} is not in allowlist",
                        )

            # 5. Quiet hours check
            quiet_err = self._check_quiet_hours(now, clean_target)
            if quiet_err is not None:
                return quiet_err

            # 6. Sliding-window rate limits, quotas, and dedupe/broadcast check
            active_clause = "(state IN ('sent', 'staged') OR (state = 'reserved' AND created_at >= ?))"
            active_cutoff = now - _STALE_RESERVATION_SECONDS

            if self.config.min_target_interval > 0:
                t_row = self._conn.execute(
                    f"SELECT MAX(COALESCE(completed_at, created_at)) FROM send_log "
                    f"WHERE target = ? AND {active_clause}",
                    (clean_target, active_cutoff),
                ).fetchone()
                last_target = t_row[0] if t_row else None
                if last_target is not None:
                    elapsed = now - float(last_target)
                    if elapsed < self.config.min_target_interval:
                        return GuardDecision(
                            allowed=False,
                            action="deny",
                            code="rate_limited",
                            reason=(
                                f"per-target interval {self.config.min_target_interval}s "
                                f"not elapsed"
                            ),
                            retry_after=max(0.0, self.config.min_target_interval - elapsed),
                        )

            if self.config.min_global_interval > 0:
                g_row = self._conn.execute(
                    f"SELECT MAX(COALESCE(completed_at, created_at)) FROM send_log "
                    f"WHERE {active_clause}",
                    (active_cutoff,),
                ).fetchone()
                last_global = g_row[0] if g_row else None
                if last_global is not None:
                    elapsed = now - float(last_global)
                    if elapsed < self.config.min_global_interval:
                        return GuardDecision(
                            allowed=False,
                            action="deny",
                            code="rate_limited",
                            reason=(
                                f"global interval {self.config.min_global_interval}s "
                                f"not elapsed"
                            ),
                            retry_after=max(0.0, self.config.min_global_interval - elapsed),
                        )

            if self.config.max_per_minute > 0:
                min_rows = self._conn.execute(
                    f"SELECT COALESCE(completed_at, created_at) AS ts FROM send_log "
                    f"WHERE {active_clause} AND COALESCE(completed_at, created_at) > ? "
                    f"ORDER BY ts ASC",
                    (active_cutoff, now - 60.0),
                ).fetchall()
                if len(min_rows) >= self.config.max_per_minute:
                    oldest = float(min_rows[len(min_rows) - self.config.max_per_minute][0])
                    return GuardDecision(
                        allowed=False,
                        action="deny",
                        code="quota_exceeded",
                        reason=f"per-minute limit {self.config.max_per_minute}/60s reached",
                        retry_after=max(0.0, oldest + 60.0 - now),
                    )

            if self.config.max_per_hour > 0:
                hr_rows = self._conn.execute(
                    f"SELECT COALESCE(completed_at, created_at) AS ts FROM send_log "
                    f"WHERE {active_clause} AND COALESCE(completed_at, created_at) > ? "
                    f"ORDER BY ts ASC",
                    (active_cutoff, now - 3600.0),
                ).fetchall()
                if len(hr_rows) >= self.config.max_per_hour:
                    oldest = float(hr_rows[len(hr_rows) - self.config.max_per_hour][0])
                    return GuardDecision(
                        allowed=False,
                        action="deny",
                        code="quota_exceeded",
                        reason=f"per-hour limit {self.config.max_per_hour}/3600s reached",
                        retry_after=max(0.0, oldest + 3600.0 - now),
                    )

            midnight_ts = self._local_midnight_epoch(now)
            if self.config.max_per_day > 0:
                day_row = self._conn.execute(
                    f"SELECT COUNT(*) FROM send_log "
                    f"WHERE {active_clause} AND COALESCE(completed_at, created_at) >= ?",
                    (active_cutoff, midnight_ts),
                ).fetchone()
                day_count = int(day_row[0]) if day_row else 0
                if day_count >= self.config.max_per_day:
                    return GuardDecision(
                        allowed=False,
                        action="deny",
                        code="quota_exceeded",
                        reason=f"daily limit {self.config.max_per_day}/day reached",
                        retry_after=max(0.0, (midnight_ts + 86400.0) - now),
                    )

            b_hash = hash_body(body)
            if self.config.dedupe_window_seconds > 0:
                dup_rows = self._conn.execute(
                    f"SELECT target, COALESCE(completed_at, created_at) AS ts FROM send_log "
                    f"WHERE body_hash = ? AND {active_clause} "
                    f"AND COALESCE(completed_at, created_at) > ? "
                    f"ORDER BY ts ASC",
                    (b_hash, active_cutoff, now - self.config.dedupe_window_seconds),
                ).fetchall()

                same_target_ts = [float(r[1]) for r in dup_rows if r[0] == clean_target]
                if same_target_ts:
                    retry_after = max(
                        0.0, same_target_ts[-1] + self.config.dedupe_window_seconds - now
                    )
                    return GuardDecision(
                        allowed=False,
                        action="deny",
                        code="duplicate_same_target",
                        reason="identical message already sent to this target recently",
                        retry_after=retry_after,
                    )

                other_targets: dict[str, float] = {}
                for row_target, row_ts in dup_rows:
                    if row_target != clean_target:
                        other_targets[row_target] = float(row_ts)

                limit = self.config.max_identical_targets_in_window
                if limit > 0 and len(other_targets) >= limit:
                    sorted_ts = sorted(other_targets.values())
                    expire_base = sorted_ts[len(sorted_ts) - limit]
                    retry_after = max(
                        0.0, expire_base + self.config.dedupe_window_seconds - now
                    )
                    return GuardDecision(
                        allowed=False,
                        action="deny",
                        code="broadcast_suppressed",
                        reason=(
                            f"identical message already sent to {len(other_targets)} "
                            f"distinct targets in window"
                        ),
                        retry_after=retry_after,
                    )

            # 7. Reserve
            reservation_id = uuid.uuid4().hex
            self._conn.execute(
                """
                INSERT INTO send_log (id, target, body_hash, state, source, created_at, completed_at, detail)
                VALUES (?, ?, ?, 'reserved', ?, ?, NULL, ?)
                """,
                (reservation_id, clean_target, b_hash, source, now, display_name or ""),
            )
            return GuardDecision(
                allowed=True,
                action="allow",
                code="ok",
                reason="ok",
                reservation_id=reservation_id,
            )

    def record_outcome(
        self,
        reservation_id: Optional[str],
        *,
        ok: bool,
        detail: str = "",
        staged: bool = False,
    ) -> None:
        safe_detail = "" if detail is None else str(detail)
        with self._tx():
            now = float(self._clock())
            self._expire_stale_reservations(now)
            should_update_state = True
            if reservation_id:
                existing = self._conn.execute(
                    "SELECT state FROM send_log WHERE id = ?", (reservation_id,)
                ).fetchone()
                if existing is not None:
                    if existing[0] != "reserved":
                        should_update_state = False
                    else:
                        new_state = ("staged" if staged else "sent") if ok else "failed"
                        self._conn.execute(
                            "UPDATE send_log SET state = ?, completed_at = ?, detail = ? WHERE id = ?",
                            (new_state, now, safe_detail, reservation_id),
                        )

            if not should_update_state:
                return

            if ok:
                self._conn.execute(
                    "UPDATE guard_state SET consecutive_failures = 0, last_sent_at = ? WHERE id = 1",
                    (now,),
                )
            else:
                st_row = self._conn.execute(
                    "SELECT consecutive_failures FROM guard_state WHERE id = 1"
                ).fetchone()
                failures = (int(st_row[0]) if st_row else 0) + 1
                threshold = self.config.circuit_breaker_threshold
                if threshold > 0 and failures >= threshold:
                    reason = f"circuit_breaker: {safe_detail[:200]}"
                    self._conn.execute(
                        """
                        UPDATE guard_state
                        SET consecutive_failures = ?, last_failure_at = ?, paused = 1, paused_reason = ?
                        WHERE id = 1
                        """,
                        (failures, now, reason),
                    )
                else:
                    self._conn.execute(
                        "UPDATE guard_state SET consecutive_failures = ?, last_failure_at = ? WHERE id = 1",
                        (failures, now),
                    )

    def is_paused(self) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT paused FROM guard_state WHERE id = 1"
            ).fetchone()
            return bool(row and row[0])

    def set_paused(self, paused: bool, reason: str = "") -> dict[str, Any]:
        with self._tx():
            if paused:
                self._conn.execute(
                    "UPDATE guard_state SET paused = 1, paused_reason = ? WHERE id = 1",
                    (reason or "manual pause",),
                )
            else:
                self._conn.execute(
                    "UPDATE guard_state SET paused = 0, paused_reason = NULL, consecutive_failures = 0 WHERE id = 1"
                )
        return self.status()

    @staticmethod
    def _approval_row_to_dict(row: tuple[Any, ...]) -> dict[str, Any]:
        return {
            "id": row[0],
            "target": row[1],
            "display_name": row[2] or "",
            "body": row[3],
            "source": row[4],
            "reason": row[5],
            "status": row[6],
            "created_at": row[7],
            "resolved_at": row[8],
        }

    def list_approvals(
        self, status: Optional[str] = "pending", limit: int = 100
    ) -> list[dict[str, Any]]:
        with self._lock:
            if status is None or status == "all":
                rows = self._conn.execute(
                    "SELECT id, target, display_name, body, source, reason, status, created_at, resolved_at "
                    "FROM approvals ORDER BY created_at ASC LIMIT ?",
                    (limit,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT id, target, display_name, body, source, reason, status, created_at, resolved_at "
                    "FROM approvals WHERE status = ? ORDER BY created_at ASC LIMIT ?",
                    (status, limit),
                ).fetchall()
            return [self._approval_row_to_dict(r) for r in rows]

    def get_approval(self, approval_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT id, target, display_name, body, source, reason, status, created_at, resolved_at "
                "FROM approvals WHERE id = ?",
                (approval_id,),
            ).fetchone()
            return self._approval_row_to_dict(row) if row else None

    def claim_approval(self, approval_id: str) -> tuple[str, Optional[dict[str, Any]]]:
        """Atomically transition a pending approval to 'delivering' so concurrent callers cannot double-send."""
        with self._tx():
            row = self._conn.execute(
                "SELECT id, target, display_name, body, source, reason, status, created_at, resolved_at "
                "FROM approvals WHERE id = ?",
                (approval_id,),
            ).fetchone()
            if row is None:
                return "not_found", None
            if row[6] != "pending":
                return "conflict", self._approval_row_to_dict(row)
            cur = self._conn.execute(
                "UPDATE approvals SET status = 'delivering' WHERE id = ? AND status = 'pending'",
                (approval_id,),
            )
            updated = self._conn.execute(
                "SELECT id, target, display_name, body, source, reason, status, created_at, resolved_at "
                "FROM approvals WHERE id = ?",
                (approval_id,),
            ).fetchone()
            if cur.rowcount != 1:
                return "conflict", (self._approval_row_to_dict(updated) if updated else None)
            return "claimed", (self._approval_row_to_dict(updated) if updated else None)

    def release_approval(
        self, approval_id: str, *, note: str = ""
    ) -> Optional[dict[str, Any]]:
        """Return a 'delivering' approval back to 'pending' when delivery was blocked or failed."""
        with self._tx():
            row = self._conn.execute(
                "SELECT id, target, display_name, body, source, reason, status, created_at, resolved_at "
                "FROM approvals WHERE id = ?",
                (approval_id,),
            ).fetchone()
            if row is None:
                return None
            if row[6] != "delivering":
                return self._approval_row_to_dict(row)
            reason = row[5]
            if note:
                reason = f"{reason} | {note}" if reason else note
            self._conn.execute(
                "UPDATE approvals SET status = 'pending', reason = ? WHERE id = ? AND status = 'delivering'",
                (reason, approval_id),
            )
            updated = self._conn.execute(
                "SELECT id, target, display_name, body, source, reason, status, created_at, resolved_at "
                "FROM approvals WHERE id = ?",
                (approval_id,),
            ).fetchone()
            return self._approval_row_to_dict(updated) if updated else None

    def resolve_approval(
        self, approval_id: str, approve: bool, *, note: str = ""
    ) -> Optional[dict[str, Any]]:
        allowed_from = ("pending", "delivering") if approve else ("pending",)
        with self._tx():
            row = self._conn.execute(
                "SELECT id, target, display_name, body, source, reason, status, created_at, resolved_at "
                "FROM approvals WHERE id = ?",
                (approval_id,),
            ).fetchone()
            if row is None:
                return None
            if row[6] not in allowed_from:
                return self._approval_row_to_dict(row)
            new_status = "approved" if approve else "rejected"
            now = float(self._clock())
            reason = row[5]
            if note:
                reason = f"{reason} | {note}" if reason else note
            self._conn.execute(
                "UPDATE approvals SET status = ?, resolved_at = ?, reason = ? WHERE id = ?",
                (new_status, now, reason, approval_id),
            )
            updated = self._conn.execute(
                "SELECT id, target, display_name, body, source, reason, status, created_at, resolved_at "
                "FROM approvals WHERE id = ?",
                (approval_id,),
            ).fetchone()
            return self._approval_row_to_dict(updated) if updated else None

    def compute_human_delay(self, body: str) -> float:
        lo = max(0.0, min(self.config.reply_delay_min, self.config.reply_delay_max))
        hi = max(lo, max(self.config.reply_delay_min, self.config.reply_delay_max))
        base = self._rng.uniform(lo, hi)
        typing = (
            len(body) / self.config.reply_chars_per_sec
            if self.config.reply_chars_per_sec > 0
            else 0.0
        )
        delay = base + typing
        if self.config.reply_delay_cap >= 0:
            delay = min(delay, self.config.reply_delay_cap)
        return max(0.0, delay)

    def status(self) -> dict[str, Any]:
        with self._lock:
            now = float(self._clock())
            active_cutoff = now - _STALE_RESERVATION_SECONDS
            active_clause = "(state IN ('sent', 'staged') OR (state = 'reserved' AND created_at >= ?))"

            st = self._conn.execute(
                "SELECT paused, paused_reason, consecutive_failures, last_failure_at, last_sent_at "
                "FROM guard_state WHERE id = 1"
            ).fetchone()
            paused = bool(st[0]) if st else False
            paused_reason = st[1] if st else None
            consecutive_failures = int(st[2]) if st else 0
            last_failure_at = st[3] if st else None
            last_sent_at = st[4] if st else None

            minute_count = int(
                self._conn.execute(
                    f"SELECT COUNT(*) FROM send_log WHERE {active_clause} "
                    f"AND COALESCE(completed_at, created_at) > ?",
                    (active_cutoff, now - 60.0),
                ).fetchone()[0]
            )
            hour_count = int(
                self._conn.execute(
                    f"SELECT COUNT(*) FROM send_log WHERE {active_clause} "
                    f"AND COALESCE(completed_at, created_at) > ?",
                    (active_cutoff, now - 3600.0),
                ).fetchone()[0]
            )
            midnight_ts = self._local_midnight_epoch(now)
            day_count = int(
                self._conn.execute(
                    f"SELECT COUNT(*) FROM send_log WHERE {active_clause} "
                    f"AND COALESCE(completed_at, created_at) >= ?",
                    (active_cutoff, midnight_ts),
                ).fetchone()[0]
            )
            staged_day_count = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM send_log WHERE state = 'staged' "
                    "AND COALESCE(completed_at, created_at) >= ?",
                    (midnight_ts,),
                ).fetchone()[0]
            )
            pending_count = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM approvals WHERE status = 'pending'"
                ).fetchone()[0]
            )
            effective_allowlist, effective_blocked = self._effective_allowlist()

        return {
            "paused": paused,
            "paused_reason": paused_reason,
            "consecutive_failures": consecutive_failures,
            "last_failure_at": last_failure_at,
            "last_sent_at": last_sent_at,
            "counts": {
                "minute": minute_count,
                "hour": hour_count,
                "day": day_count,
                "staged": staged_day_count,
            },
            "limits": {
                "min_target_interval": self.config.min_target_interval,
                "min_global_interval": self.config.min_global_interval,
                "max_per_minute": self.config.max_per_minute,
                "max_per_hour": self.config.max_per_hour,
                "max_per_day": self.config.max_per_day,
                "dedupe_window_seconds": self.config.dedupe_window_seconds,
                "max_identical_targets_in_window": self.config.max_identical_targets_in_window,
                "max_body_len": self.config.max_body_len,
                "circuit_breaker_threshold": self.config.circuit_breaker_threshold,
            },
            "pending_approvals": pending_count,
            "config": {
                "allowed_targets": sorted(effective_allowlist),
                "require_allowlist": self.config.require_allowlist,
                "blocked_targets": sorted(effective_blocked),
                "allow_groups": self.config.allow_groups,
                "block_xml_payloads": self.config.block_xml_payloads,
                "quiet_hours": self.config.quiet_hours,
                "quiet_hours_exempt_self": self.config.quiet_hours_exempt_self,
                "approval_mode": self.config.approval_mode,
                "state_file": self.config.state_file or ":memory:",
            },
        }
