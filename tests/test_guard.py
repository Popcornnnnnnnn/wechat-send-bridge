from __future__ import annotations

import os
import random
import stat
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from guard import GuardConfig, SendGuard


class _USEastern2026TZ(tzinfo):
    """Fallback US Eastern tzinfo for Windows environments without IANA tzdata."""

    def utcoffset(self, dt: datetime | None) -> timedelta:
        if dt is None:
            return timedelta(hours=-5)
        key = (dt.month, dt.day, dt.hour, dt.minute)
        if key < (3, 8, 2, 0):
            return timedelta(hours=-5)
        if key < (11, 1, 1, 0):
            return timedelta(hours=-4)
        if key < (11, 1, 2, 0):
            return timedelta(hours=-4 if dt.fold == 0 else -5)
        return timedelta(hours=-5)

    def dst(self, dt: datetime | None) -> timedelta:
        return timedelta(hours=1) if self.utcoffset(dt) == timedelta(hours=-4) else timedelta(0)

    def tzname(self, dt: datetime | None) -> str:
        return "EDT" if self.utcoffset(dt) == timedelta(hours=-4) else "EST"

    def fromutc(self, dt: datetime) -> datetime:
        naive = dt.replace(tzinfo=None)
        if datetime(2026, 3, 8, 7, 0) <= naive < datetime(2026, 11, 1, 6, 0):
            return dt - timedelta(hours=4)
        return dt - timedelta(hours=5)


def _ny_tz() -> tzinfo:
    try:
        return ZoneInfo("America/New_York")
    except ZoneInfoNotFoundError:
        return _USEastern2026TZ()


class FakeClock:
    def __init__(self, initial: float = 1_700_000_000.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


class TestGuardConfig(unittest.TestCase):
    def test_defaults_and_from_env(self) -> None:
        cfg = GuardConfig.from_env({})
        self.assertEqual(cfg.allowed_targets, ("filehelper",))
        self.assertTrue(cfg.require_allowlist)
        self.assertFalse(cfg.allow_groups)
        self.assertEqual(cfg.max_body_len, 500)
        self.assertTrue(cfg.block_xml_payloads)
        self.assertEqual(cfg.min_target_interval, 10.0)
        self.assertEqual(cfg.min_global_interval, 3.0)
        self.assertEqual(cfg.max_per_minute, 3)
        self.assertEqual(cfg.max_per_hour, 25)
        self.assertEqual(cfg.max_per_day, 120)
        self.assertEqual(cfg.approval_mode, "off")
        self.assertIsNone(cfg.state_file)

    def test_from_env_overrides(self) -> None:
        env = {
            "ALLOWED_TARGETS": "alice, bob , ",
            "REQUIRE_ALLOWLIST": "0",
            "BLOCKED_TARGETS": "mallory",
            "ALLOW_GROUPS": "true",
            "MAX_REPLY_LEN": "240",
            "BLOCK_XML_PAYLOADS": "false",
            "MIN_INTERVAL": "5",
            "MIN_GLOBAL_INTERVAL": "1.5",
            "MAX_PER_MINUTE": "4",
            "MAX_PER_HOUR": "20",
            "MAX_PER_DAY": "80",
            "DEDUPE_WINDOW_SECONDS": "120",
            "MAX_IDENTICAL_TARGETS": "3",
            "QUIET_HOURS": "23:30-07:30",
            "QUIET_HOURS_EXEMPT_SELF": "0",
            "CIRCUIT_BREAKER_THRESHOLD": "5",
            "APPROVAL_MODE": "non_allowlist",
            "REPLY_DELAY_MIN": "1.0",
            "REPLY_DELAY_MAX": "2.0",
            "REPLY_CHARS_PER_SEC": "15",
            "REPLY_DELAY_CAP": "8.0",
            "BRIDGE_STATE_FILE": "/tmp/guard-test.sqlite",
        }
        cfg = GuardConfig.from_env(env)
        self.assertEqual(cfg.allowed_targets, ("alice", "bob"))
        self.assertFalse(cfg.require_allowlist)
        self.assertEqual(cfg.blocked_targets, ("mallory",))
        self.assertTrue(cfg.allow_groups)
        self.assertEqual(cfg.max_body_len, 240)
        self.assertFalse(cfg.block_xml_payloads)
        self.assertEqual(cfg.min_target_interval, 5.0)
        self.assertEqual(cfg.min_global_interval, 1.5)
        self.assertEqual(cfg.max_per_minute, 4)
        self.assertEqual(cfg.max_per_hour, 20)
        self.assertEqual(cfg.max_per_day, 80)
        self.assertEqual(cfg.dedupe_window_seconds, 120.0)
        self.assertEqual(cfg.max_identical_targets_in_window, 3)
        self.assertEqual(cfg.quiet_hours, "23:30-07:30")
        self.assertFalse(cfg.quiet_hours_exempt_self)
        self.assertEqual(cfg.circuit_breaker_threshold, 5)
        self.assertEqual(cfg.approval_mode, "non_allowlist")
        self.assertEqual(cfg.state_file, "/tmp/guard-test.sqlite")

    def test_from_dict_and_validation(self) -> None:
        cfg = GuardConfig.from_dict(
            {
                "allowed_targets": ["alice", "bob"],
                "require_allowlist": False,
                "quiet_hours": "01:00-06:00",
                "approval_mode": "all",
            }
        )
        self.assertEqual(cfg.allowed_targets, ("alice", "bob"))
        self.assertFalse(cfg.require_allowlist)
        self.assertEqual(cfg.quiet_hours, "01:00-06:00")
        self.assertEqual(cfg.approval_mode, "all")

        with self.assertRaises(ValueError):
            GuardConfig(quiet_hours="25:00-07:00")
        with self.assertRaises(ValueError):
            GuardConfig(quiet_hours="invalid")
        with self.assertRaises(ValueError):
            GuardConfig.from_env({"QUIET_HOURS": "bad"})
        with self.assertRaises(ValueError):
            GuardConfig.from_env({"QUIET_HOURS": "24:00-07:00"})
        with self.assertRaises(ValueError):
            GuardConfig(approval_mode="bogus")


class TestSendGuard(unittest.TestCase):
    def _make_guard(self, clock: FakeClock | None = None, **cfg_kwargs: object) -> SendGuard:
        clk = clock or FakeClock()
        cfg = GuardConfig(**cfg_kwargs)  # type: ignore[arg-type]
        return SendGuard(cfg, clock=clk, local_time_fn=time.gmtime, rng=random.Random(42))

    def test_allowlist_and_blocklist(self) -> None:
        clk = FakeClock()
        with self._make_guard(clk, allowed_targets=(), require_allowlist=True) as guard:
            # filehelper is implicitly allowed
            d1 = guard.check_and_reserve("filehelper", "ping")
            self.assertTrue(d1.allowed)
            self.assertEqual(d1.code, "ok")

            # unknown target blocked by allowlist
            d2 = guard.check_and_reserve("stranger", "hi")
            self.assertFalse(d2.allowed)
            self.assertEqual(d2.code, "target_not_allowlisted")

            # empty target
            d3 = guard.check_and_reserve("   ", "hi")
            self.assertFalse(d3.allowed)
            self.assertEqual(d3.code, "invalid_target")

        # blocklist overrides allowlist including filehelper
        with self._make_guard(
            clk,
            allowed_targets=("alice", "filehelper"),
            blocked_targets=("alice", "filehelper"),
            require_allowlist=False,
        ) as guard:
            for tgt in ("alice", "filehelper"):
                d = guard.check_and_reserve(tgt, "hello")
                self.assertFalse(d.allowed)
                self.assertEqual(d.code, "target_blocked")

    def test_group_blocking(self) -> None:
        clk = FakeClock()
        with self._make_guard(
            clk,
            allowed_targets=("alice", "room1@chatroom"),
            allow_groups=False,
        ) as guard:
            d1 = guard.check_and_reserve("room1@chatroom", "hi")
            self.assertFalse(d1.allowed)
            self.assertEqual(d1.code, "group_disabled")

            d2 = guard.check_and_reserve("alice", "hi", is_group=True)
            self.assertFalse(d2.allowed)
            self.assertEqual(d2.code, "group_disabled")

        with self._make_guard(
            clk,
            allowed_targets=("room1@chatroom",),
            allow_groups=True,
        ) as guard:
            d3 = guard.check_and_reserve("room1@chatroom", "hi", is_group=True)
            self.assertTrue(d3.allowed)

    def test_content_validation_xml_and_length(self) -> None:
        clk = FakeClock()
        with self._make_guard(clk, max_body_len=10, block_xml_payloads=True) as guard:
            for bad in ("", "   ", "[image]", "<msg><app/></msg>", "<?xml version='1.0'?>", "<sysmsg/>", " <tag>"):
                d = guard.check_and_reserve("filehelper", bad)
                self.assertFalse(d.allowed, msg=f"expected block for {bad!r}")
                self.assertEqual(d.code, "content_blocked")

            too_long = guard.check_and_reserve("filehelper", "x" * 11)
            self.assertFalse(too_long.allowed)
            self.assertEqual(too_long.code, "content_blocked")

            ok = guard.check_and_reserve("filehelper", "x" * 10)
            self.assertTrue(ok.allowed)

    def test_intervals_per_target_and_global(self) -> None:
        clk = FakeClock()
        with self._make_guard(
            clk,
            allowed_targets=("alice", "bob"),
            min_target_interval=10.0,
            min_global_interval=3.0,
            max_per_minute=20,
        ) as guard:
            r1 = guard.check_and_reserve("alice", "msg 1")
            self.assertTrue(r1.allowed)
            guard.record_outcome(r1.reservation_id, ok=True)

            # 1s later: different target still hits min_global_interval=3.0
            clk.advance(1.0)
            r2 = guard.check_and_reserve("bob", "msg 2")
            self.assertFalse(r2.allowed)
            self.assertEqual(r2.code, "rate_limited")
            self.assertAlmostEqual(r2.retry_after, 2.0, places=3)

            # 3s total elapsed: bob allowed, alice still blocked by min_target_interval=10.0
            clk.advance(2.0)
            r3 = guard.check_and_reserve("alice", "msg 3")
            self.assertFalse(r3.allowed)
            self.assertEqual(r3.code, "rate_limited")
            self.assertAlmostEqual(r3.retry_after, 7.0, places=3)

            r4 = guard.check_and_reserve("bob", "msg 4")
            self.assertTrue(r4.allowed)
            guard.record_outcome(r4.reservation_id, ok=True)

            # advance past alice's 10s interval (and global 3s)
            clk.advance(7.0)
            r5 = guard.check_and_reserve("alice", "msg 5")
            self.assertTrue(r5.allowed)

    def test_sliding_quotas_minute_hour_and_local_midnight(self) -> None:
        # 2026-01-01 23:55:00 UTC = 1767311700.0
        clk = FakeClock(1_767_311_700.0)
        with self._make_guard(
            clk,
            allowed_targets=("alice",),
            min_target_interval=0.0,
            min_global_interval=0.0,
            max_per_minute=2,
            max_per_hour=4,
            max_per_day=5,
            dedupe_window_seconds=0.0,
        ) as guard:
            # 2 sends at t=0, t=10
            for idx in range(2):
                d = guard.check_and_reserve("alice", f"m{idx}")
                self.assertTrue(d.allowed)
                guard.record_outcome(d.reservation_id, ok=True)
                clk.advance(10.0)

            # t=20: 3rd in minute denied, retry_after == 40s (when t=0 expires at t=60)
            d_min = guard.check_and_reserve("alice", "m2")
            self.assertFalse(d_min.allowed)
            self.assertEqual(d_min.code, "quota_exceeded")
            self.assertAlmostEqual(d_min.retry_after, 40.0, places=3)

            # Advance to t=60 -> t=0 aged out of 60s window; advance 10s between sends so t=10 ages out
            clk.advance(40.0)
            for idx in range(2, 4):
                d = guard.check_and_reserve("alice", f"m{idx}")
                self.assertTrue(d.allowed)
                guard.record_outcome(d.reservation_id, ok=True)
                clk.advance(10.0)

            # Now 4 sent in hour (at t=0, 10, 60, 70); at t=80 + 120 = 200, retry_after == 3400.0
            clk.advance(120.0)
            d_hr = guard.check_and_reserve("alice", "m4")
            self.assertFalse(d_hr.allowed)
            self.assertEqual(d_hr.code, "quota_exceeded")
            self.assertAlmostEqual(d_hr.retry_after, 3400.0, places=3)

            # Advance 3400s (now t=3600.0) -> m0 at t=0 aged out of 3600s window
            clk.advance(3400.0)
            d_hr_ok = guard.check_and_reserve("alice", "m4")
            self.assertTrue(d_hr_ok.allowed)

        # Separate test for daily quota reset across local midnight (UTC+8)
        # UTC 2026-01-01 15:59:00 = 2026-01-01 23:59:00 UTC+8
        clk_day = FakeClock(1_767_283_140.0)
        with SendGuard(
            GuardConfig(
                allowed_targets=("alice",),
                min_target_interval=0.0,
                min_global_interval=0.0,
                max_per_minute=10,
                max_per_hour=10,
                max_per_day=2,
                dedupe_window_seconds=0.0,
            ),
            clock=clk_day,
            local_time_fn=lambda ts: time.gmtime(ts + 8 * 3600),
            rng=random.Random(1),
        ) as guard:
            for idx in range(2):
                d = guard.check_and_reserve("alice", f"d{idx}")
                self.assertTrue(d.allowed)
                guard.record_outcome(d.reservation_id, ok=True)

            denied = guard.check_and_reserve("alice", "d2")
            self.assertFalse(denied.allowed)
            self.assertEqual(denied.code, "quota_exceeded")
            self.assertAlmostEqual(denied.retry_after, 60.0, places=3)

            # Advance past UTC+8 midnight (61 seconds)
            clk_day.advance(61.0)
            allowed_new_day = guard.check_and_reserve("alice", "d3")
            self.assertTrue(allowed_new_day.allowed)

    def test_duplicate_same_target_and_broadcast_suppression(self) -> None:
        clk = FakeClock()
        with self._make_guard(
            clk,
            allowed_targets=("alice", "bob", "carol"),
            min_target_interval=0.0,
            min_global_interval=0.0,
            max_per_minute=20,
            dedupe_window_seconds=300.0,
            max_identical_targets_in_window=2,
        ) as guard:
            d1 = guard.check_and_reserve("alice", "Hello   World!")
            self.assertTrue(d1.allowed)
            guard.record_outcome(d1.reservation_id, ok=True)

            # Same target + normalized identical text denied
            clk.advance(5.0)
            dup = guard.check_and_reserve("alice", " hello world!\n")
            self.assertFalse(dup.allowed)
            self.assertEqual(dup.code, "duplicate_same_target")
            self.assertAlmostEqual(dup.retry_after, 295.0, places=3)

            # 2nd distinct target allowed
            d2 = guard.check_and_reserve("bob", "hello world!")
            self.assertTrue(d2.allowed)
            guard.record_outcome(d2.reservation_id, ok=True)

            # 3rd distinct target denied (broadcast_suppressed)
            clk.advance(5.0)
            bcast = guard.check_and_reserve("carol", "HELLO WORLD!")
            self.assertFalse(bcast.allowed)
            self.assertEqual(bcast.code, "broadcast_suppressed")
            self.assertAlmostEqual(bcast.retry_after, 290.0, places=3)

            # After dedupe window expires for alice (t=301), carol is allowed
            clk.advance(291.0)
            d3 = guard.check_and_reserve("carol", "hello world!")
            self.assertTrue(d3.allowed)

    def test_stale_reservation_expires_after_120s(self) -> None:
        clk = FakeClock()
        with self._make_guard(
            clk,
            allowed_targets=("alice",),
            min_target_interval=500.0,
            dedupe_window_seconds=500.0,
        ) as guard:
            r1 = guard.check_and_reserve("alice", "abandoned")
            self.assertTrue(r1.allowed)
            # Never call record_outcome; advance 125s so reservation expires
            clk.advance(125.0)
            r2 = guard.check_and_reserve("alice", "abandoned")
            self.assertTrue(r2.allowed)

    def test_quiet_hours_overnight_and_self_exemption(self) -> None:
        # 2026-01-01 23:45:00 UTC
        clk = FakeClock(1_767_311_100.0)
        with self._make_guard(
            clk,
            allowed_targets=("alice", "filehelper"),
            quiet_hours="23:30-07:30",
            quiet_hours_exempt_self=True,
        ) as guard:
            d_alice = guard.check_and_reserve("alice", "late ping")
            self.assertFalse(d_alice.allowed)
            self.assertEqual(d_alice.code, "quiet_hours")
            # 15m to midnight + 7h30m = 27900s
            self.assertAlmostEqual(d_alice.retry_after, 27900.0, places=2)

            d_self = guard.check_and_reserve("filehelper", "note to self")
            self.assertTrue(d_self.allowed)

            # 02:00 UTC (2h15m later) still quiet
            clk.advance(2 * 3600 + 15 * 60)
            d_alice2 = guard.check_and_reserve("alice", "still late")
            self.assertFalse(d_alice2.allowed)
            self.assertEqual(d_alice2.code, "quiet_hours")
            self.assertAlmostEqual(d_alice2.retry_after, 5.5 * 3600, places=2)

            # 07:30 UTC (5h30m later) allowed
            clk.advance(5.5 * 3600)
            d_alice3 = guard.check_and_reserve("alice", "good morning")
            self.assertTrue(d_alice3.allowed)

        # When quiet_hours_exempt_self=False, filehelper is also blocked
        clk2 = FakeClock(1_767_311_100.0)
        with self._make_guard(
            clk2,
            quiet_hours="23:30-07:30",
            quiet_hours_exempt_self=False,
        ) as guard:
            d = guard.check_and_reserve("filehelper", "blocked")
            self.assertFalse(d.allowed)
            self.assertEqual(d.code, "quiet_hours")

    def test_circuit_breaker_and_unpause_reset(self) -> None:
        clk = FakeClock()
        with self._make_guard(
            clk,
            min_target_interval=0.0,
            min_global_interval=0.0,
            circuit_breaker_threshold=2,
        ) as guard:
            r1 = guard.check_and_reserve("filehelper", "first")
            self.assertTrue(r1.allowed)
            guard.record_outcome(r1.reservation_id, ok=False, detail="timeout 1")
            self.assertFalse(guard.is_paused())
            self.assertEqual(guard.status()["consecutive_failures"], 1)

            # A success resets consecutive failures
            r2 = guard.check_and_reserve("filehelper", "second")
            guard.record_outcome(r2.reservation_id, ok=True)
            self.assertEqual(guard.status()["consecutive_failures"], 0)

            # Two failures trip circuit breaker
            r3 = guard.check_and_reserve("filehelper", "third")
            guard.record_outcome(r3.reservation_id, ok=False, detail="err 1")
            r4 = guard.check_and_reserve("filehelper", "fourth")
            guard.record_outcome(r4.reservation_id, ok=False, detail="header mismatch")

            self.assertTrue(guard.is_paused())
            st = guard.status()
            self.assertTrue(st["paused"])
            self.assertTrue(st["paused_reason"].startswith("circuit_breaker:"))
            self.assertIn("header mismatch", st["paused_reason"])

            blocked = guard.check_and_reserve("filehelper", "fifth")
            self.assertFalse(blocked.allowed)
            self.assertEqual(blocked.code, "queue_paused")

            # Unpause clears paused_reason and consecutive_failures
            resumed = guard.set_paused(False)
            self.assertFalse(resumed["paused"])
            self.assertIsNone(resumed["paused_reason"])
            self.assertEqual(resumed["consecutive_failures"], 0)

            r5 = guard.check_and_reserve("filehelper", "sixth")
            self.assertTrue(r5.allowed)

    def test_approval_modes(self) -> None:
        clk = FakeClock()
        with self._make_guard(
            clk,
            allowed_targets=("filehelper",),
            approval_mode="non_allowlist",
        ) as guard:
            self.assertTrue(guard.check_and_reserve("filehelper", "ok").allowed)
            req = guard.check_and_reserve("alice", "hello alice", display_name="Alice")
            self.assertFalse(req.allowed)
            self.assertEqual(req.action, "require_approval")
            self.assertEqual(req.code, "approval_required")
            self.assertIsNotNone(req.approval_id)

            pending = guard.list_approvals("pending")
            self.assertEqual(len(pending), 1)
            self.assertEqual(pending[0]["target"], "alice")
            self.assertEqual(pending[0]["display_name"], "Alice")

            clk.advance(5.0)
            bypassed = guard.check_and_reserve(
                "alice", "hello alice", bypass_approval=True, source="approval"
            )
            self.assertTrue(bypassed.allowed)
            guard.record_outcome(bypassed.reservation_id, ok=True)
            resolved = guard.resolve_approval(req.approval_id or "", True)
            self.assertIsNotNone(resolved)
            self.assertEqual(resolved["status"], "approved")
            self.assertEqual(guard.list_approvals("pending"), [])

        with self._make_guard(clk, approval_mode="all") as guard:
            req_all = guard.check_and_reserve("filehelper", "even self needs approval")
            self.assertFalse(req_all.allowed)
            self.assertEqual(req_all.action, "require_approval")
            rejected = guard.resolve_approval(req_all.approval_id or "", False, note="no")
            self.assertIsNotNone(rejected)
            self.assertEqual(rejected["status"], "rejected")

    def test_compute_human_delay(self) -> None:
        guard = self._make_guard(
            reply_delay_min=2.0,
            reply_delay_max=6.0,
            reply_chars_per_sec=10.0,
            reply_delay_cap=10.0,
        )
        try:
            short = guard.compute_human_delay("hello")
            self.assertGreaterEqual(short, 2.5)
            self.assertLessEqual(short, 6.5)

            long = guard.compute_human_delay("x" * 200)
            self.assertEqual(long, 10.0)
        finally:
            guard.close()

    def test_sqlite_persistence_permissions_and_concurrency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "state.sqlite"
            clk = FakeClock()
            cfg = GuardConfig(
                allowed_targets=("filehelper",),
                min_target_interval=0.0,
                min_global_interval=0.0,
                max_per_minute=5,
                max_per_day=5,
                dedupe_window_seconds=0.0,
                state_file=str(db_path),
            )
            g1 = SendGuard(cfg, clock=clk, local_time_fn=time.gmtime)
            if os.name != "nt":
                mode = stat.S_IMODE(os.stat(db_path).st_mode)
                self.assertEqual(mode, 0o600)

            # Spawn 12 concurrent threads competing for 5 daily/minute slots
            results: list[bool] = []
            lock = threading.Lock()

            def worker(idx: int) -> None:
                d = g1.check_and_reserve("filehelper", f"msg-{idx}")
                if d.allowed:
                    g1.record_outcome(d.reservation_id, ok=True)
                with lock:
                    results.append(d.allowed)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            self.assertEqual(sum(1 for ok in results if ok), 5)
            if os.name != "nt":
                for suffix in ("", "-wal", "-shm"):
                    candidate = Path(str(db_path) + suffix)
                    if candidate.exists():
                        self.assertEqual(stat.S_IMODE(os.stat(candidate).st_mode), 0o600)
            g1.set_paused(True, "persist check")
            g1.close()

            # Reopen on the same file and verify state persisted
            g2 = SendGuard(cfg, clock=clk, local_time_fn=time.gmtime)
            try:
                st = g2.status()
                self.assertTrue(st["paused"])
                self.assertEqual(st["paused_reason"], "persist check")
                self.assertEqual(st["counts"]["minute"], 5)
                self.assertEqual(st["counts"]["day"], 5)
            finally:
                g2.close()

    def test_quiet_hours_daytime_span(self) -> None:
        # 2026-01-01 08:59:00 UTC
        clk = FakeClock(datetime(2026, 1, 1, 8, 59, tzinfo=timezone.utc).timestamp())
        with self._make_guard(
            clk,
            allowed_targets=("alice",),
            quiet_hours="09:00-17:00",
            quiet_hours_exempt_self=True,
        ) as guard:
            self.assertTrue(guard.check_and_reserve("alice", "before").allowed)
            clk.advance(60.0)  # 09:00:00
            d = guard.check_and_reserve("alice", "inside")
            self.assertFalse(d.allowed)
            self.assertEqual(d.code, "quiet_hours")
            self.assertAlmostEqual(d.retry_after, 8 * 3600.0, places=2)

            clk.advance(8 * 3600.0)  # 17:00:00
            self.assertTrue(guard.check_and_reserve("alice", "after").allowed)

    def test_dst_boundary_daily_quota(self) -> None:
        ny = _ny_tz()
        local_ny = lambda ts: datetime.fromtimestamp(ts, ny).timetuple()

        # Spring-forward day (2026-03-08, 23h day): 14:00 EDT after 02:00->03:00 jump
        clk_spring = FakeClock(datetime(2026, 3, 8, 14, 0, tzinfo=ny).timestamp())
        with SendGuard(
            GuardConfig(
                allowed_targets=("alice",),
                min_target_interval=0.0,
                min_global_interval=0.0,
                max_per_minute=10,
                max_per_hour=10,
                max_per_day=1,
                dedupe_window_seconds=0.0,
            ),
            clock=clk_spring,
            local_time_fn=local_ny,
        ) as guard:
            # First send at 00:30 EST (same local day before 02:00 jump) -> record manually via clock back/forward
            r1 = guard.check_and_reserve("alice", "spring-1")
            self.assertTrue(r1.allowed)
            guard.record_outcome(r1.reservation_id, ok=True)

            # Another send same day -> blocked (retry_after ~10h until 2026-03-09 00:00 EDT)
            d2 = guard.check_and_reserve("alice", "spring-2")
            self.assertFalse(d2.allowed)
            self.assertEqual(d2.code, "quota_exceeded")

            # Advance to 2026-03-08 23:59 EDT (still same day) -> still blocked
            clk_spring.now = datetime(2026, 3, 8, 23, 59, tzinfo=ny).timestamp()
            self.assertFalse(guard.check_and_reserve("alice", "spring-3").allowed)

            # Advance to 2026-03-09 00:01 EDT -> new local day, allowed
            clk_spring.now = datetime(2026, 3, 9, 0, 1, tzinfo=ny).timestamp()
            self.assertTrue(guard.check_and_reserve("alice", "spring-4").allowed)

        # Fall-back day (2026-11-01, 25h day): send at 00:30 EDT, check at 14:00 EST (14.5h elapsed)
        clk_fall = FakeClock(datetime(2026, 11, 1, 0, 30, fold=0, tzinfo=ny).timestamp())
        with SendGuard(
            GuardConfig(
                allowed_targets=("alice",),
                min_target_interval=0.0,
                min_global_interval=0.0,
                max_per_minute=10,
                max_per_hour=10,
                max_per_day=1,
                dedupe_window_seconds=0.0,
            ),
            clock=clk_fall,
            local_time_fn=local_ny,
        ) as guard:
            r1 = guard.check_and_reserve("alice", "fall-1")
            self.assertTrue(r1.allowed)
            guard.record_outcome(r1.reservation_id, ok=True)

            # At 14:00 EST on same 25h day (00:30 was 14.5h ago!), quota=1 must still see fall-1
            clk_fall.now = datetime(2026, 11, 1, 14, 0, tzinfo=ny).timestamp()
            d_same = guard.check_and_reserve("alice", "fall-2")
            self.assertFalse(d_same.allowed)
            self.assertEqual(d_same.code, "quota_exceeded")

            # At 2026-11-02 00:01 EST -> resets
            clk_fall.now = datetime(2026, 11, 2, 0, 1, tzinfo=ny).timestamp()
            self.assertTrue(guard.check_and_reserve("alice", "fall-3").allowed)

    def test_record_outcome_on_expired_reservation_and_none_detail(self) -> None:
        clk = FakeClock()
        with self._make_guard(clk, circuit_breaker_threshold=1) as guard:
            r1 = guard.check_and_reserve("filehelper", "stale test")
            self.assertTrue(r1.allowed)
            clk.advance(130.0)
            # Directly calling record_outcome on expired reservation must not trip circuit breaker
            guard.record_outcome(r1.reservation_id, ok=False, detail="late")
            self.assertFalse(guard.is_paused())
            self.assertEqual(guard.status()["consecutive_failures"], 0)

            # None detail must not raise TypeError when slicing
            r2 = guard.check_and_reserve("filehelper", "real failure")
            self.assertTrue(r2.allowed)
            guard.record_outcome(r2.reservation_id, ok=False, detail=None)  # type: ignore[arg-type]
            self.assertTrue(guard.is_paused())
            self.assertEqual(guard.status()["paused_reason"], "circuit_breaker: ")

    def test_approval_mode_respects_blocked_and_group_filters(self) -> None:
        clk = FakeClock()
        with self._make_guard(
            clk,
            blocked_targets=("mallory",),
            allow_groups=False,
            approval_mode="all",
        ) as guard:
            d_blk = guard.check_and_reserve("mallory", "hi")
            self.assertFalse(d_blk.allowed)
            self.assertEqual(d_blk.action, "deny")
            self.assertEqual(d_blk.code, "target_blocked")

            d_grp = guard.check_and_reserve("room@chatroom", "hi")
            self.assertFalse(d_grp.allowed)
            self.assertEqual(d_grp.action, "deny")
            self.assertEqual(d_grp.code, "group_disabled")

            self.assertEqual(guard.list_approvals("all"), [])

    def test_atomic_approval_claim_release_and_idempotency(self) -> None:
        clk = FakeClock()
        with self._make_guard(clk, approval_mode="non_allowlist") as guard:
            req = guard.check_and_reserve("alice", "approve me")
            appr_id = req.approval_id or ""

            status1, claimed = guard.claim_approval(appr_id)
            self.assertEqual(status1, "claimed")
            self.assertEqual(claimed["status"], "delivering")

            # Second concurrent claim fails with conflict
            status2, conflict = guard.claim_approval(appr_id)
            self.assertEqual(status2, "conflict")
            self.assertEqual(conflict["status"], "delivering")

            # Cannot reject while delivering
            rej_while_busy = guard.resolve_approval(appr_id, False)
            self.assertEqual(rej_while_busy["status"], "delivering")

            # Release returns to pending
            released = guard.release_approval(appr_id)
            self.assertEqual(released["status"], "pending")

            # Re-claim and approve -> cannot subsequently reject/re-approve
            status3, _ = guard.claim_approval(appr_id)
            self.assertEqual(status3, "claimed")
            approved = guard.resolve_approval(appr_id, True)
            self.assertEqual(approved["status"], "approved")
            self.assertEqual(guard.resolve_approval(appr_id, False)["status"], "approved")

    def test_dynamic_target_overrides_and_staged_counts(self) -> None:
        clk = FakeClock()
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "guard-overrides.sqlite"
            cfg = GuardConfig(
                allowed_targets=(),
                require_allowlist=True,
                min_target_interval=0.0,
                min_global_interval=0.0,
                max_per_minute=2,
                dedupe_window_seconds=300.0,
                state_file=str(db_path),
            )
            with SendGuard(cfg, clock=clk, local_time_fn=time.gmtime) as guard:
                self.assertFalse(guard.is_target_allowlisted("peer1@im.wechat"))
                self.assertTrue(guard.is_target_allowlisted("filehelper"))
                self.assertFalse(
                    guard.is_target_allowlisted("filehelper", include_implicit_filehelper=False)
                )
                guard.allow_target("peer1@im.wechat")
                self.assertTrue(guard.is_target_allowlisted("peer1@im.wechat"))

                r1 = guard.check_and_reserve("peer1@im.wechat", "staged hello")
                self.assertTrue(r1.allowed)
                guard.record_outcome(r1.reservation_id, ok=True, detail="staged", staged=True)

                st = guard.status()
                self.assertEqual(st["counts"]["minute"], 1)
                self.assertEqual(st["counts"]["staged"], 1)

                # Dedupe applies uniformly to staged messages
                dup = guard.check_and_reserve("peer1@im.wechat", "staged hello")
                self.assertFalse(dup.allowed)
                self.assertEqual(dup.code, "duplicate_same_target")

                guard.block_target("peer1@im.wechat")
                self.assertFalse(guard.is_target_allowlisted("peer1@im.wechat"))

            with SendGuard(cfg, clock=clk, local_time_fn=time.gmtime) as reopened:
                self.assertFalse(reopened.is_target_allowlisted("peer1@im.wechat"))
                self.assertIn("peer1@im.wechat", reopened.status()["config"]["blocked_targets"])
                self.assertEqual(reopened.status()["counts"]["staged"], 1)


if __name__ == "__main__":
    unittest.main()
