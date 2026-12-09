from __future__ import annotations

import http.client
import http.server
import json
import os
import random
import socket
import stat
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import bridge as bridge_mod
from bridge import (
    BridgeApp,
    DASH,
    MAX_REQUEST_BYTES,
    OneBotTransport,
    WxSendTransport,
    build_transport,
    make_server,
)
from guard import GuardConfig, SendGuard
from ilink import ILinkTransport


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
    os.chmod(script_path, stat.S_IRWXU)
    return script_path


class FakeClock:
    def __init__(self, initial: float = 1_700_000_000.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


class TestBridgeServer(unittest.TestCase):
    def _http(
        self, base_url: str, method: str, path: str, body: dict | None = None
    ) -> tuple[int, dict | list | str, dict[str, str]]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(base_url + path, data=data, method=method)
        if body is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                raw = resp.read().decode("utf-8")
                hdrs = {k.lower(): v for k, v in resp.headers.items()}
                ct = hdrs.get("content-type", "")
                parsed = json.loads(raw) if "application/json" in ct else raw
                return resp.status, parsed, hdrs
        except urllib.error.HTTPError as err:
            try:
                raw = err.read().decode("utf-8")
                hdrs = {k.lower(): v for k, v in err.headers.items()}
                try:
                    parsed = json.loads(raw)
                except Exception:
                    parsed = raw
                return err.code, parsed, hdrs
            finally:
                err.close()

    def _start_server(
        self,
        cfg: GuardConfig,
        *,
        clock: FakeClock | None = None,
        rules: dict | None = None,
        sender_fn=None,
        send_mode: str = "send",
    ):
        clk = clock or FakeClock()
        sent: list[tuple[str, str, str]] = []

        def default_sender(target: str, text: str, display_name: str = "") -> tuple[bool, str]:
            sent.append((target, text, display_name))
            return True, '{"state":"sent"}'

        guard = SendGuard(cfg, clock=clk, local_time_fn=time.gmtime, rng=random.Random(7))
        app = BridgeApp(
            guard=guard,
            sender=sender_fn or default_sender,
            rules_loader=lambda: (rules if rules is not None else {}),
            self_wxid="wxid_me",
            reply_prefix="auto:",
            enable_self_echo=False,
            send_mode=send_mode,
            log_fn=lambda _m: None,
        )
        srv = make_server("127.0.0.1", 0, app=app)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        host, port = srv.server_address
        base_url = f"http://{host}:{port}"
        return srv, app, guard, sent, clk, base_url

    def _stop_server(self, srv, app, guard) -> None:
        srv.shutdown()
        srv.server_close()
        app.shutdown()
        guard.close()

    def test_send_guardrails_and_circuit_breaker(self) -> None:
        cfg = GuardConfig(
            allowed_targets=("filehelper",),
            require_allowlist=True,
            min_target_interval=10.0,
            min_global_interval=0.0,
            circuit_breaker_threshold=2,
        )
        fail_flag = {"fail": False}
        sent: list[tuple[str, str, str]] = []

        def flaky_sender(target: str, text: str, display_name: str = "") -> tuple[bool, str]:
            if fail_flag["fail"]:
                return False, "window not frontmost"
            sent.append((target, text, display_name))
            return True, "ok"

        srv, app, guard, _, clk, base = self._start_server(cfg, sender_fn=flaky_sender)
        try:
            # Allowed target succeeds
            code, data, _ = self._http(
                base, "POST", "/send", {"target": "filehelper", "text": "ping 1"}
            )
            self.assertEqual(code, 200)
            self.assertEqual(data["status"], "ok")
            self.assertEqual(len(sent), 1)

            # Non-allowlisted target returns 403
            code, data, _ = self._http(
                base, "POST", "/send", {"target": "stranger", "text": "hello"}
            )
            self.assertEqual(code, 403)
            self.assertEqual(data["code"], "target_not_allowlisted")

            # Immediate repeat to filehelper returns 429 with Retry-After
            code, data, hdrs = self._http(
                base, "POST", "/send", {"target": "filehelper", "text": "ping 2"}
            )
            self.assertEqual(code, 429)
            self.assertEqual(data["code"], "rate_limited")
            self.assertIn("retry-after", hdrs)

            # Advance clock and fail twice -> 502 and trips circuit breaker
            fail_flag["fail"] = True
            for idx in range(2):
                clk.advance(15.0)
                code, data, _ = self._http(
                    base, "POST", "/send", {"target": "filehelper", "text": f"fail {idx}"}
                )
                self.assertEqual(code, 502)
                self.assertEqual(data["status"], "failed")

            # Now paused -> 403 queue_paused
            clk.advance(15.0)
            code, data, _ = self._http(
                base, "POST", "/send", {"target": "filehelper", "text": "after trip"}
            )
            self.assertEqual(code, 403)
            self.assertEqual(data["code"], "queue_paused")

            # Check GET /status
            code, st, _ = self._http(base, "GET", "/status")
            self.assertEqual(code, 200)
            self.assertTrue(st["paused"])
            self.assertTrue(st["paused_reason"].startswith("circuit_breaker:"))
        finally:
            self._stop_server(srv, app, guard)

    def test_approval_queue_approve_reject_and_control(self) -> None:
        cfg = GuardConfig(
            allowed_targets=("filehelper",),
            approval_mode="non_allowlist",
            min_target_interval=0.0,
            min_global_interval=0.0,
        )
        fail_state = {"fail": False}
        sent: list[tuple[str, str, str]] = []

        def sender(target: str, text: str, display_name: str = "") -> tuple[bool, str]:
            if fail_state["fail"]:
                return False, "transport error"
            sent.append((target, text, display_name))
            return True, "delivered"

        srv, app, guard, _, _, base = self._start_server(cfg, sender_fn=sender)
        try:
            # Non-allowlisted target queued for approval (202)
            code, data, _ = self._http(
                base,
                "POST",
                "/send",
                {"target": "alice", "display_name": "Alice", "text": "hello alice"},
            )
            self.assertEqual(code, 202)
            self.assertEqual(data["status"], "approval_required")
            appr_id = data["approval_id"]

            # Listed in GET /approvals
            code, items, _ = self._http(base, "GET", "/approvals")
            self.assertEqual(code, 200)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["id"], appr_id)

            # Pause via /control -> /approve denied 403 and remains pending
            code, ctl, _ = self._http(
                base, "POST", "/control", {"paused": True, "reason": "hold"}
            )
            self.assertEqual(code, 200)
            self.assertTrue(ctl["paused"])

            code, den, _ = self._http(base, "POST", "/approve", {"id": appr_id})
            self.assertEqual(code, 403)
            self.assertEqual(den["code"], "queue_paused")
            self.assertEqual(len(self._http(base, "GET", "/approvals")[1]), 1)

            # Resume via /control
            code, ctl, _ = self._http(base, "POST", "/control", {"paused": False})
            self.assertEqual(code, 200)
            self.assertFalse(ctl["paused"])

            # Transport failure keeps approval pending and returns 502
            fail_state["fail"] = True
            code, failed, _ = self._http(base, "POST", "/approve", {"id": appr_id})
            self.assertEqual(code, 502)
            self.assertEqual(failed["approval"]["status"], "pending")

            # Retry approve when transport succeeds -> 200 and status becomes approved
            fail_state["fail"] = False
            code, ok_resp, _ = self._http(base, "POST", "/approve", {"id": appr_id})
            self.assertEqual(code, 200)
            self.assertEqual(ok_resp["approval"]["status"], "approved")
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0], ("alice", "hello alice", "Alice"))

            # Re-approving returns 409 conflict
            code, conflict, _ = self._http(base, "POST", "/approve", {"id": appr_id})
            self.assertEqual(code, 409)

            # Create second approval and reject it
            code, data2, _ = self._http(
                base, "POST", "/send", {"target": "bob", "text": "hello bob"}
            )
            self.assertEqual(code, 202)
            appr_id2 = data2["approval_id"]
            code, rej, _ = self._http(
                base, "POST", "/reject", {"id": appr_id2, "note": "not now"}
            )
            self.assertEqual(code, 200)
            self.assertEqual(rej["approval"]["status"], "rejected")
            self.assertEqual(self._http(base, "GET", "/approvals")[1], [])
        finally:
            self._stop_server(srv, app, guard)

    def test_onebot_async_humanized_delay_and_pause_abort(self) -> None:
        cfg = GuardConfig(
            allowed_targets=("alice",),
            min_target_interval=0.0,
            min_global_interval=0.0,
            reply_delay_min=0.05,
            reply_delay_max=0.05,
            reply_chars_per_sec=1000.0,
            reply_delay_cap=1.0,
        )
        rules = {
            "allow_groups": False,
            "rules": [
                {
                    "senders": ["alice"],
                    "contains": "ping",
                    "reply": "auto: pong {text}",
                    "target": "alice",
                    "target_name": "Alice",
                }
            ],
        }
        srv, app, guard, sent, _, base = self._start_server(cfg, rules=rules)
        try:
            # Ignored cases: group, xml, reply_prefix, self message
            for ev in (
                {
                    "post_type": "message",
                    "user_id": "alice",
                    "group_id": "g1@chatroom",
                    "message": [{"type": "text", "data": {"text": "ping"}}],
                },
                {
                    "post_type": "message",
                    "user_id": "alice",
                    "message": [{"type": "text", "data": {"text": "<msg/>"}}],
                },
                {
                    "post_type": "message",
                    "user_id": "alice",
                    "message": [{"type": "text", "data": {"text": "auto: loop"}}],
                },
                {
                    "post_type": "message",
                    "user_id": "wxid_me",
                    "self_id": "wxid_me",
                    "message": [{"type": "text", "data": {"text": "ping"}}],
                },
            ):
                code, resp, _ = self._http(base, "POST", "/onebot", ev)
                self.assertEqual(code, 200)
                self.assertEqual(resp["status"], "ok")
            self.assertTrue(app.wait_idle(timeout=2.0))
            self.assertEqual(sent, [])

            # Valid inbound event enqueues async reply and delivers after delay
            t0 = time.monotonic()
            code, resp, _ = self._http(
                base,
                "POST",
                "/onebot",
                {
                    "post_type": "message",
                    "user_id": "alice",
                    "sender": {"nickname": "Alice"},
                    "message": [{"type": "text", "data": {"text": "ping"}}],
                },
            )
            self.assertEqual(code, 200)
            self.assertEqual(resp["status"], "ok")
            self.assertTrue(app.wait_idle(timeout=2.0))
            elapsed = time.monotonic() - t0
            self.assertGreaterEqual(elapsed, 0.04)
            self.assertEqual(sent, [("alice", "auto: pong ping", "Alice")])
        finally:
            self._stop_server(srv, app, guard)

        # Pause during delay slice aborts before transport is invoked
        cfg_slow = GuardConfig(
            allowed_targets=("alice",),
            reply_delay_min=0.8,
            reply_delay_max=0.8,
            reply_chars_per_sec=1000.0,
            reply_delay_cap=2.0,
        )
        srv2, app2, guard2, sent2, _, base2 = self._start_server(cfg_slow, rules=rules)
        try:
            self._http(
                base2,
                "POST",
                "/onebot",
                {
                    "post_type": "message",
                    "user_id": "alice",
                    "message": [{"type": "text", "data": {"text": "ping"}}],
                },
            )
            code, _, _ = self._http(
                base2, "POST", "/control", {"paused": True, "reason": "abort test"}
            )
            self.assertEqual(code, 200)
            self.assertTrue(app2.wait_idle(timeout=1.5))
            self.assertEqual(sent2, [])
        finally:
            self._stop_server(srv2, app2, guard2)

        # Self-echo & default_reply + GET /events check
        cfg3 = GuardConfig(
            allowed_targets=("filehelper", "bob"),
            min_target_interval=0.0,
            min_global_interval=0.0,
            reply_delay_min=0.0,
            reply_delay_max=0.0,
            reply_chars_per_sec=1000.0,
            reply_delay_cap=0.0,
        )
        rules3 = {"enable_self_echo": True, "default_reply": "ack: {text}"}
        srv3, app3, guard3, sent3, _, base3 = self._start_server(cfg3, rules=rules3)
        try:
            self._http(
                base3,
                "POST",
                "/onebot",
                {
                    "post_type": "message",
                    "user_id": "filehelper",
                    "message": [{"type": "text", "data": {"text": "test self"}}],
                },
            )
            self._http(
                base3,
                "POST",
                "/onebot",
                {
                    "post_type": "message",
                    "user_id": "bob",
                    "sender": {"nickname": "Bob"},
                    "message": [{"type": "text", "data": {"text": "hey"}}],
                },
            )
            self.assertTrue(app3.wait_idle(timeout=2.0))
            self.assertEqual(
                sent3,
                [
                    ("filehelper", "auto: test self", "File Transfer"),
                    ("bob", "ack: hey", "Bob"),
                ],
            )
            code, events, _ = self._http(base3, "GET", "/events")
            self.assertEqual(code, 200)
            self.assertGreaterEqual(len(events), 4)
        finally:
            self._stop_server(srv3, app3, guard3)

    def test_wxsend_subprocess_transport(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ok_script = _write_fake_wxsend(
                Path(tmp),
                "fake_wxsend_ok",
                "import json, sys\n"
                "req = json.load(sys.stdin)\n"
                "assert req['target'] == 'filehelper'\n"
                "assert req['display_name'] == 'File Transfer'\n"
                "assert req['body'] == 'hi'\n"
                "print(json.dumps({'state': 'sent', 'target': req['target']}))\n",
            )

            t_ok = WxSendTransport(str(ok_script))
            ok, detail = t_ok("filehelper", "hi", "File Transfer")
            self.assertTrue(ok)
            self.assertIn('"sent"', detail)

            err_script = _write_fake_wxsend(
                Path(tmp),
                "fake_wxsend_err",
                "import json, sys\n"
                "sys.stdin.read()\n"
                "print(json.dumps({'state': 'failed', 'detail': 'header mismatch', 'exit_code': 6}))\n"
                "sys.exit(6)\n",
            )

            t_err = WxSendTransport(str(err_script))
            ok2, detail2 = t_err("alice", "hi", "Alice")
            self.assertFalse(ok2)
            self.assertEqual(detail2, "header mismatch")

    def test_wxsend_transport_windows_missing_binary_returns_friendly_error(self) -> None:
        with (
            mock.patch.object(bridge_mod.sys, "platform", "win32"),
            mock.patch.object(bridge_mod.os.path, "exists", return_value=False),
        ):
            tr = WxSendTransport(bin_path=bridge_mod._DEFAULT_WXSEND_BIN)
            ok, detail = tr("filehelper", "hi")
        self.assertFalse(ok)
        self.assertIn("wxsend is macOS-only", detail)
        self.assertIn("BRIDGE_TRANSPORT=ilink", detail)

    def test_dashboard_xss_escaping(self) -> None:
        cfg = GuardConfig()
        srv, app, guard, _, _, base = self._start_server(cfg)
        try:
            code, html_body, _ = self._http(base, "GET", "/")
            self.assertEqual(code, 200)
            self.assertIsInstance(html_body, str)
            self.assertIn("function esc(", html_body)
            self.assertIn("Pending Approvals", html_body)
            # Every template interpolation of event, approval, or ilink sender fields must pass through esc()
            self.assertNotIn("${e.", DASH)
            self.assertNotIn("${a.", DASH)
            self.assertNotIn("${s.", DASH)
            self.assertIn("esc(e.text", DASH)
            self.assertIn("esc(a.body", DASH)
            self.assertIn("esc(s.sender_id", DASH)
            self.assertIn("this.dataset.id", DASH)
            self.assertIn("this.dataset.sender", DASH)
            self.assertIn('id="dn"', DASH)
            self.assertIn('id="draftOnly"', DASH)
            self.assertIn("Pending iLink Senders", DASH)
        finally:
            self._stop_server(srv, app, guard)

    def test_unknown_get_returns_404_and_non_string_send_returns_400(self) -> None:
        cfg = GuardConfig()
        srv, app, guard, _, _, base = self._start_server(cfg)
        try:
            code, body, _ = self._http(base, "GET", "/favicon.ico")
            self.assertEqual(code, 404)
            self.assertEqual(body["status"], "not found")

            code, html_idx, _ = self._http(base, "GET", "/index.html")
            self.assertEqual(code, 200)
            self.assertIn("WeChat auto-reply monitor", html_idx)

            for bad_payload in (
                {"target": 123, "text": "hi"},
                {"target": "filehelper", "text": ["hi"]},
                {"target": "filehelper", "text": "hi", "display_name": 99},
                {"target": "filehelper", "text": "hi", "is_group": "yes"},
            ):
                code, err, _ = self._http(base, "POST", "/send", bad_payload)
                self.assertEqual(code, 400, msg=f"payload={bad_payload!r}")
        finally:
            self._stop_server(srv, app, guard)

    def test_rule_target_override_and_group_message_type(self) -> None:
        cfg = GuardConfig(
            allowed_targets=("alice", "bob"),
            min_target_interval=0.0,
            min_global_interval=0.0,
            reply_delay_min=0.0,
            reply_delay_max=0.0,
            reply_chars_per_sec=1000.0,
            reply_delay_cap=0.0,
        )
        rules = {
            "allow_groups": False,
            "rules": [
                {
                    "senders": ["alice"],
                    "contains": "forward",
                    "reply": "fwd: {text}",
                    "target": "bob",
                }
            ],
        }
        srv, app, guard, sent, _, base = self._start_server(cfg, rules=rules)
        try:
            # Rule overrides target without target_name -> must NOT leak Alice into display_name
            code, _, _ = self._http(
                base,
                "POST",
                "/onebot",
                {
                    "post_type": "message",
                    "user_id": "alice",
                    "sender": {"nickname": "Alice"},
                    "message": [{"type": "text", "data": {"text": "forward me"}}],
                },
            )
            self.assertEqual(code, 200)
            self.assertTrue(app.wait_idle(timeout=2.0))
            self.assertEqual(sent, [("bob", "fwd: forward me", "bob")])

            # message_type='group' without group_id must still be blocked when allow_groups=False
            code, _, _ = self._http(
                base,
                "POST",
                "/onebot",
                {
                    "post_type": "message",
                    "message_type": "group",
                    "user_id": "alice",
                    "sender": {"nickname": "Alice"},
                    "message": [{"type": "text", "data": {"text": "forward me"}}],
                },
            )
            self.assertEqual(code, 200)
            self.assertTrue(app.wait_idle(timeout=2.0))
            self.assertEqual(len(sent), 1)

            # Malformed sender / message[0].data must not crash handler
            code, _, _ = self._http(
                base,
                "POST",
                "/onebot",
                {
                    "post_type": "message",
                    "user_id": "alice",
                    "sender": "not-a-dict",
                    "message": [{"type": "text", "data": "not-a-dict"}],
                },
            )
            self.assertEqual(code, 200)
        finally:
            self._stop_server(srv, app, guard)

    def test_content_length_limits_and_csrf_guards(self) -> None:
        cfg = GuardConfig(
            allowed_targets=("filehelper",),
            min_target_interval=0.0,
            min_global_interval=0.0,
        )
        srv, app, guard, sent, _, base = self._start_server(cfg)
        parsed = urllib.parse.urlparse(base)
        host, port = parsed.hostname or "127.0.0.1", parsed.port or 80
        try:
            # Oversized Content-Length -> 413 (send raw HTTP header without uploading 1 MiB)
            with socket.create_connection((host, port), timeout=5) as sock:
                req = (
                    f"POST /send HTTP/1.1\r\n"
                    f"Host: {host}:{port}\r\n"
                    f"Content-Length: {MAX_REQUEST_BYTES + 1}\r\n"
                    f"Connection: close\r\n\r\n"
                ).encode("ascii")
                sock.sendall(req)
                raw_resp = sock.recv(4096).decode("utf-8", errors="replace")
            self.assertIn("413", raw_resp.splitlines()[0])

            # Invalid / negative Content-Length -> 400
            for bad_len in ("abc", "-5"):
                with socket.create_connection((host, port), timeout=5) as sock:
                    req = (
                        f"POST /send HTTP/1.1\r\n"
                        f"Host: {host}:{port}\r\n"
                        f"Content-Length: {bad_len}\r\n"
                        f"Connection: close\r\n\r\n"
                    ).encode("ascii")
                    sock.sendall(req)
                    raw_resp = sock.recv(4096).decode("utf-8", errors="replace")
                self.assertIn("400", raw_resp.splitlines()[0], msg=f"len={bad_len}")

            # CSRF: cross-site Sec-Fetch-Site -> 403
            conn = http.client.HTTPConnection(host, port, timeout=5)
            payload = json.dumps({"target": "filehelper", "text": "hi"})
            conn.request(
                "POST",
                "/send",
                body=payload,
                headers={"Content-Type": "application/json", "Sec-Fetch-Site": "cross-site"},
            )
            r_sfs = conn.getresponse()
            r_sfs.read()
            conn.close()
            self.assertEqual(r_sfs.status, 403)

            # CSRF: mismatched Origin -> 403
            conn = http.client.HTTPConnection(host, port, timeout=5)
            conn.request(
                "POST",
                "/send",
                body=payload,
                headers={"Content-Type": "application/json", "Origin": "https://evil.example"},
            )
            r_orig = conn.getresponse()
            r_orig.read()
            conn.close()
            self.assertEqual(r_orig.status, 403)

            # Matching Origin + same-origin Sec-Fetch-Site -> 200
            conn = http.client.HTTPConnection(host, port, timeout=5)
            conn.request(
                "POST",
                "/send",
                body=payload,
                headers={
                    "Content-Type": "application/json",
                    "Origin": f"http://{host}:{port}",
                    "Sec-Fetch-Site": "same-origin",
                },
            )
            r_ok = conn.getresponse()
            r_ok.read()
            conn.close()
            self.assertEqual(r_ok.status, 200)
            self.assertEqual(len(sent), 1)
        finally:
            self._stop_server(srv, app, guard)

    def test_concurrent_approve_delivers_only_once(self) -> None:
        cfg = GuardConfig(
            allowed_targets=("filehelper",),
            approval_mode="non_allowlist",
            min_target_interval=0.0,
            min_global_interval=0.0,
        )
        entered = threading.Event()
        release = threading.Event()
        sent: list[tuple[str, str, str]] = []
        sent_lock = threading.Lock()

        def slow_sender(target: str, text: str, display_name: str = "") -> tuple[bool, str]:
            entered.set()
            release.wait(timeout=2.0)
            with sent_lock:
                sent.append((target, text, display_name))
            return True, "sent"

        srv, app, guard, _, _, base = self._start_server(cfg, sender_fn=slow_sender)
        try:
            code, data, _ = self._http(
                base, "POST", "/send", {"target": "alice", "text": "race check"}
            )
            self.assertEqual(code, 202)
            appr_id = data["approval_id"]

            results: list[int] = []
            res_lock = threading.Lock()

            def caller() -> None:
                c, _, _ = self._http(base, "POST", "/approve", {"id": appr_id})
                with res_lock:
                    results.append(c)

            t1 = threading.Thread(target=caller)
            t2 = threading.Thread(target=caller)
            t1.start()
            self.assertTrue(entered.wait(timeout=2.0))
            t2.start()
            t2.join(timeout=2.0)
            release.set()
            t1.join(timeout=2.0)

            self.assertEqual(sorted(results), [200, 409])
            self.assertEqual(len(sent), 1)
        finally:
            self._stop_server(srv, app, guard)

    def test_onebot_transport(self) -> None:
        received: list[tuple[str, dict]] = []
        mode = {"resp": {"status": "ok", "retcode": 0}, "http_code": 200}

        class MockOneBotHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a) -> None:
                pass

            def do_POST(self) -> None:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n))
                received.append((self.headers.get("Authorization") or "", body))
                raw = json.dumps(mode["resp"]).encode("utf-8")
                self.send_response(mode["http_code"])
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockOneBotHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        host, port = srv.server_address
        try:
            tr = OneBotTransport(
                send_api=f"http://{host}:{port}/send_private_msg",
                token="tok123",
                timeout=3.0,
            )
            ok, detail = tr("alice", "hello")
            self.assertTrue(ok)
            self.assertIn('"ok"', detail)
            self.assertEqual(received[0][0], "Bearer tok123")
            self.assertEqual(received[0][1]["user_id"], "alice")

            mode["resp"] = {"status": "failed", "retcode": 100}
            ok2, _ = tr("alice", "fail-json")
            self.assertFalse(ok2)

            mode["http_code"] = 500
            ok3, detail3 = tr("alice", "fail-http")
            self.assertFalse(ok3)
            self.assertTrue(detail3.startswith("ERR "))

            # OneBotTransport refuses draft_only=True without making a network request
            before_n = len(received)
            ok4, detail4 = tr("alice", "draft", draft_only=True)
            self.assertFalse(ok4)
            self.assertIn("draft_only", detail4)
            self.assertEqual(len(received), before_n)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_wxsend_draft_only_stage_mode_and_guard_enforcement(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stage_script = _write_fake_wxsend(
                Path(tmp),
                "fake_wxsend_stage",
                "import json, sys\n"
                "req = json.load(sys.stdin)\n"
                "state = 'staged' if req.get('draft_only') else 'sent'\n"
                "print(json.dumps({'state': state, 'target': req['target'], 'draft_only': bool(req.get('draft_only'))}))\n",
            )

            tr = WxSendTransport(str(stage_script))
            ok_stage, out_stage = tr("filehelper", "draft body", "File Transfer", draft_only=True)
            self.assertTrue(ok_stage)
            self.assertEqual(json.loads(out_stage)["state"], "staged")

            cfg = GuardConfig(
                allowed_targets=("filehelper", "alice"),
                require_allowlist=True,
                min_target_interval=0.0,
                min_global_interval=0.0,
                max_per_minute=2,
                dedupe_window_seconds=300.0,
                reply_delay_min=0.0,
                reply_delay_max=0.0,
                reply_delay_cap=0.0,
            )
            rules = {
                "rules": [
                    {
                        "senders": ["alice"],
                        "contains": "draft",
                        "reply": "staged reply: {text}",
                        "draft_only": True,
                    }
                ]
            }
            srv, app, guard, _, _, base = self._start_server(
                cfg, rules=rules, sender_fn=tr, send_mode="send"
            )
            try:
                # 1. Per-request draft_only=True stages cleanly & logs staged event/status
                code, resp, _ = self._http(
                    base,
                    "POST",
                    "/send",
                    {"target": "filehelper", "text": "hello draft", "draft_only": True},
                )
                self.assertEqual(code, 200)
                self.assertEqual(resp["state"], "staged")
                self.assertTrue(resp["draft_only"])

                # 2. Per-rule draft_only=True stages via /onebot async worker
                code, _, _ = self._http(
                    base,
                    "POST",
                    "/onebot",
                    {
                        "post_type": "message",
                        "user_id": "alice",
                        "sender": {"nickname": "Alice"},
                        "message": [{"type": "text", "data": {"text": "draft this"}}],
                    },
                )
                self.assertEqual(code, 200)
                self.assertTrue(app.wait_idle(timeout=2.0))

                # 3. SendGuard enforces quota & dedupe uniformly across staged messages (2/2 minute limit used!)
                code, dup_err, _ = self._http(
                    base,
                    "POST",
                    "/send",
                    {"target": "filehelper", "text": "third msg", "draft_only": True},
                )
                self.assertEqual(code, 429)
                self.assertEqual(dup_err["code"], "quota_exceeded")

                # 4. Non-allowlisted target still denied even with draft_only=True
                code, allow_err, _ = self._http(
                    base,
                    "POST",
                    "/send",
                    {"target": "stranger", "text": "hi", "draft_only": True},
                )
                self.assertEqual(code, 403)
                self.assertEqual(allow_err["code"], "target_not_allowlisted")

                # 5. Control endpoint switches global send_mode to stage and status/events reflect it
                code, ctl_st, _ = self._http(base, "POST", "/control", {"send_mode": "stage"})
                self.assertEqual(code, 200)
                self.assertEqual(ctl_st["send_mode"], "stage")
                self.assertEqual(ctl_st["counts"]["staged"], 2)

                code, events, _ = self._http(base, "GET", "/events")
                self.assertEqual(code, 200)
                staged_events = [e for e in events if e.get("state") == "staged"]
                self.assertEqual(len(staged_events), 2)
                self.assertEqual(staged_events[0]["mode"], "stage")
            finally:
                self._stop_server(srv, app, guard)

    def test_ilink_localhost_only_client_check_and_bad_requests(self) -> None:
        cfg = GuardConfig()
        srv, app, guard, _, _, base = self._start_server(cfg)
        try:
            code, _, _ = self._http(base, "GET", "/ilink/pending?status=bogus")
            self.assertEqual(code, 400)
            code, _, _ = self._http(base, "POST", "/ilink/approve", {"sender_id": ""})
            self.assertEqual(code, 400)
            code, _, _ = self._http(base, "POST", "/ilink/reject", {})
            self.assertEqual(code, 400)

            # Verify non-loopback remote IP is rejected on Handler._is_loopback_client
            handler_cls = srv.RequestHandlerClass
            dummy = object.__new__(handler_cls)
            dummy.client_address = ("192.168.1.50", 12345)
            self.assertFalse(dummy._is_loopback_client())
            dummy.client_address = ("127.0.0.1", 12345)
            self.assertTrue(dummy._is_loopback_client())
            dummy.client_address = ("::1", 12345)
            self.assertTrue(dummy._is_loopback_client())
        finally:
            self._stop_server(srv, app, guard)

    def test_env_bridge_send_mode_and_ilink_transport_builder(self) -> None:
        with mock.patch.dict(
            os.environ,
            {"BRIDGE_SEND_MODE": "stage", "BRIDGE_TRANSPORT": "ilink"},
            clear=False,
        ):
            tr = build_transport()
            try:
                self.assertIsInstance(tr, ILinkTransport)
            finally:
                tr.client.close()
            app = BridgeApp(start_worker=False)
            try:
                self.assertEqual(app.send_mode, "stage")
                self.assertIsInstance(app.sender, ILinkTransport)
            finally:
                app.shutdown()

    def test_non_loopback_and_dns_rebinding_rejected_on_operator_endpoints(self) -> None:
        cfg = GuardConfig(allowed_targets=("filehelper",))
        srv, app, guard, _, _, base = self._start_server(cfg)
        parsed = urllib.parse.urlparse(base)
        host, port = parsed.hostname or "127.0.0.1", parsed.port or 80
        try:
            # DNS-rebinding Host header blocked even when Origin and Sec-Fetch-Site match Host
            rebind_host = f"rebind.attacker:{port}"
            for path in ("/control", "/send", "/approve", "/reject", "/ilink/approve", "/ilink/reject"):
                conn = http.client.HTTPConnection(host, port, timeout=5)
                conn.request(
                    "POST",
                    path,
                    body=json.dumps({"paused": True, "sender_id": "u1", "id": "a1", "target": "filehelper", "text": "x"}),
                    headers={
                        "Host": rebind_host,
                        "Origin": f"http://{rebind_host}",
                        "Sec-Fetch-Site": "same-origin",
                        "Content-Type": "application/json",
                    },
                )
                resp = conn.getresponse()
                resp.read()
                conn.close()
                self.assertEqual(resp.status, 403, msg=f"expected 403 on POST {path}")

            for gpath in ("/", "/events", "/status", "/approvals", "/ilink/pending"):
                conn = http.client.HTTPConnection(host, port, timeout=5)
                conn.request("GET", gpath, headers={"Host": rebind_host})
                resp = conn.getresponse()
                resp.read()
                conn.close()
                self.assertEqual(resp.status, 403, msg=f"expected 403 on GET {gpath}")

            # Non-loopback client_address rejected on operator GET/POST, while POST /onebot stays usable
            import io

            handler_cls = srv.RequestHandlerClass
            for method, path in (
                ("GET", "/status"),
                ("GET", "/events"),
                ("GET", "/approvals"),
                ("GET", "/ilink/pending"),
                ("GET", "/"),
                ("POST", "/control"),
                ("POST", "/send"),
                ("POST", "/approve"),
                ("POST", "/reject"),
                ("POST", "/ilink/approve"),
                ("POST", "/ilink/reject"),
            ):
                dummy = object.__new__(handler_cls)
                dummy.server = srv
                dummy.client_address = ("192.168.1.50", 54321)
                dummy.path = path
                dummy.headers = {"Host": f"127.0.0.1:{port}", "Content-Length": "2"}
                dummy.rfile = io.BytesIO(b"{}")
                out_buf = io.BytesIO()
                dummy.wfile = out_buf
                captured_codes: list[int] = []
                dummy.send_response = lambda code, message=None: captured_codes.append(code)  # type: ignore[method-assign]
                dummy.send_header = lambda k, v: None  # type: ignore[method-assign]
                dummy.end_headers = lambda: None  # type: ignore[method-assign]
                getattr(dummy, f"do_{method}")()
                self.assertEqual(captured_codes, [403], msg=f"expected 403 for remote {method} {path}")

            # Remote POST /onebot without browser Origin/Sec-Fetch-Site still works
            dummy_ob = object.__new__(handler_cls)
            dummy_ob.server = srv
            dummy_ob.client_address = ("192.168.1.50", 54321)
            dummy_ob.path = "/onebot"
            body_bytes = json.dumps({"post_type": "meta_event"}).encode("utf-8")
            dummy_ob.headers = {"Host": f"192.168.1.10:{port}", "Content-Length": str(len(body_bytes))}
            dummy_ob.rfile = io.BytesIO(body_bytes)
            dummy_ob.wfile = io.BytesIO()
            ob_codes: list[int] = []
            dummy_ob.send_response = lambda code, message=None: ob_codes.append(code)  # type: ignore[method-assign]
            dummy_ob.send_header = lambda k, v: None  # type: ignore[method-assign]
            dummy_ob.end_headers = lambda: None  # type: ignore[method-assign]
            dummy_ob.do_POST()
            self.assertEqual(ob_codes, [200])
        finally:
            self._stop_server(srv, app, guard)

    def test_live_send_mode_switch_after_onebot_enqueue_stages_delivery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stage_script = _write_fake_wxsend(
                Path(tmp),
                "fake_wxsend_live_stage",
                "import json, sys\n"
                "req = json.load(sys.stdin)\n"
                "state = 'staged' if req.get('draft_only') else 'sent'\n"
                "print(json.dumps({'state': state, 'target': req['target'], 'draft_only': bool(req.get('draft_only'))}))\n",
            )

            cfg = GuardConfig(
                allowed_targets=("alice",),
                min_target_interval=0.0,
                min_global_interval=0.0,
                reply_delay_min=0.35,
                reply_delay_max=0.35,
                reply_chars_per_sec=1000.0,
                reply_delay_cap=1.0,
            )
            rules = {
                "rules": [
                    {
                        "senders": ["alice"],
                        "contains": "ping",
                        "reply": "pong {text}",
                        "draft_only": False,
                    }
                ]
            }
            srv, app, guard, _, _, base = self._start_server(
                cfg, rules=rules, sender_fn=WxSendTransport(str(stage_script)), send_mode="send"
            )
            try:
                # Enqueue while send_mode == 'send'
                code, _, _ = self._http(
                    base,
                    "POST",
                    "/onebot",
                    {
                        "post_type": "message",
                        "user_id": "alice",
                        "sender": {"nickname": "Alice"},
                        "message": [{"type": "text", "data": {"text": "ping"}}],
                    },
                )
                self.assertEqual(code, 200)

                # Switch send_mode to 'stage' during humanized delay window
                code, st, _ = self._http(base, "POST", "/control", {"send_mode": "stage"})
                self.assertEqual(code, 200)
                self.assertEqual(st["send_mode"], "stage")

                self.assertTrue(app.wait_idle(timeout=2.0))
                _, events, _ = self._http(base, "GET", "/events")
                staged_events = [e for e in events if e.get("state") == "staged"]
                self.assertEqual(len(staged_events), 1)
                self.assertEqual(staged_events[0]["mode"], "stage")
            finally:
                self._stop_server(srv, app, guard)


    def test_status_exposes_transport_and_ilink_metadata(self) -> None:
        from ilink import ILinkClient, ILinkConfig

        cfg = GuardConfig(allowed_targets=("filehelper",))
        with tempfile.TemporaryDirectory() as tmp:
            token_path = Path(tmp) / "ilink-token.json"
            token_path.write_text(
                json.dumps(
                    {
                        "bot_token": "tok_" + "mock_secret_status",
                        "ilink_bot_id": "bot@im.bot",
                        "ilink_user_id": "owner@im.wechat",
                    }
                ),
                encoding="utf-8",
            )
            if os.name != "nt":
                os.chmod(token_path, stat.S_IRUSR | stat.S_IWUSR)
            state_db = Path(tmp) / "bridge-state.sqlite"
            icfg = ILinkConfig(token_file=str(token_path), state_db_path=str(state_db))
            clean_env = {
                k: ""
                for k in (
                    "ILINK_TOKEN_FILE",
                    "ILINK_STATE_DB",
                    "BRIDGE_STATE_FILE",
                    "BRIDGE_TRANSPORT",
                )
            }
            with ILinkClient(icfg) as iclient, SendGuard(cfg) as g_status:
                iclient.store.record_unknown_sender(
                    "u_pend@im.wechat", display_name="Pending", preview="hello"
                )
                poll_gate = threading.Event()

                def _stub_get_updates(**_kwargs):
                    poll_gate.wait(timeout=0.05)
                    return {"ret": 0, "msgs": [], "get_updates_buf": ""}

                with (
                    mock.patch.dict(os.environ, clean_env, clear=False),
                    mock.patch.object(iclient, "get_updates", side_effect=_stub_get_updates),
                ):
                    srv = make_server(
                        "127.0.0.1",
                        0,
                        guard=g_status,
                        sender=ILinkTransport(client=iclient),
                        ilink_config=icfg,
                        ilink_client=iclient,
                        ilink_store=iclient.store,
                        start_ilink_poller=True,
                        start_worker=False,
                        log_fn=lambda _m: None,
                    )
                    app = srv.app  # type: ignore[attr-defined]
                    t = threading.Thread(target=srv.serve_forever, daemon=True)
                    t.start()
                    port = srv.server_address[1]
                    base = f"http://127.0.0.1:{port}"
                    try:
                        code, st, _ = self._http(base, "GET", "/status")
                        self.assertEqual(code, 200)
                        self.assertEqual(st["transport"], "ilink")
                        self.assertTrue(st["ilink_authenticated"])
                        self.assertTrue(st["ilink_poller_running"])
                        self.assertFalse(st["supports_stage"])
                        self.assertEqual(st["ilink_pending"], 1)
                    finally:
                        poll_gate.set()
                        srv.shutdown()
                        srv.server_close()
                        app.shutdown()

                    self.assertFalse(app.status()["ilink_poller_running"])

            # Production path (sender=None): test BRIDGE_TRANSPORT=ilink (unauthenticated),
            # wxsend, onebot, plus explicit OneBotTransport and custom stage callable.
            with mock.patch.dict(
                os.environ,
                {
                    **clean_env,
                    "BRIDGE_TRANSPORT": "ilink",
                    "ILINK_TOKEN_FILE": str(Path(tmp) / "missing-token.json"),
                },
                clear=False,
            ):
                with SendGuard(cfg) as g_prod_ilink:
                    app_prod_ilink = BridgeApp(
                        guard=g_prod_ilink,
                        start_worker=False,
                        log_fn=lambda _m: None,
                    )
                    try:
                        st_prod = app_prod_ilink.status()
                        self.assertEqual(st_prod["transport"], "ilink")
                        self.assertFalse(st_prod["ilink_authenticated"])
                        self.assertFalse(st_prod["supports_stage"])
                    finally:
                        app_prod_ilink.shutdown()

            for env_transport, expected_stage in (("wxsend", True), ("onebot", False)):
                with mock.patch.dict(
                    os.environ,
                    {**clean_env, "BRIDGE_TRANSPORT": env_transport},
                    clear=False,
                ):
                    with SendGuard(cfg) as g_env:
                        app_env = BridgeApp(
                            guard=g_env,
                            start_worker=False,
                            log_fn=lambda _m: None,
                        )
                        try:
                            st_env = app_env.status()
                            self.assertEqual(st_env["transport"], env_transport)
                            self.assertFalse(st_env["ilink_authenticated"])
                            self.assertEqual(st_env["supports_stage"], expected_stage)
                        finally:
                            app_env.shutdown()

        # Explicit OneBotTransport + custom callables (with and without draft_only)
        with mock.patch.dict(os.environ, clean_env, clear=False):
            with SendGuard(cfg) as g_ob:
                app_ob = BridgeApp(
                    guard=g_ob,
                    sender=OneBotTransport(),
                    start_worker=False,
                    log_fn=lambda _m: None,
                )
                try:
                    st_ob = app_ob.status()
                    self.assertEqual(st_ob["transport"], "onebot")
                    self.assertFalse(st_ob["supports_stage"])
                finally:
                    app_ob.shutdown()

            srv_plain, app_plain, guard_plain, _, _, base_plain = self._start_server(
                cfg, sender_fn=lambda target, text, dn="": "ok"
            )
            try:
                code, st_plain, _ = self._http(base_plain, "GET", "/status")
                self.assertEqual(code, 200)
                self.assertEqual(st_plain["transport"], "custom")
                self.assertFalse(st_plain["supports_stage"])
            finally:
                self._stop_server(srv_plain, app_plain, guard_plain)

            srv_stage, app_stage, guard_stage, _, _, base_stage = self._start_server(
                cfg, sender_fn=lambda target, text, dn="", draft_only=False: "ok"
            )
            try:
                code, st_stage, _ = self._http(base_stage, "GET", "/status")
                self.assertEqual(code, 200)
                self.assertEqual(st_stage["transport"], "custom")
                self.assertTrue(st_stage["supports_stage"])
            finally:
                self._stop_server(srv_stage, app_stage, guard_stage)

        self.assertIn("transportPill.textContent = 'Transport: ' + transportName", DASH)
        self.assertIn("ilinkPill.textContent =", DASH)
        self.assertNotIn("transportPill.innerHTML", DASH)
        self.assertNotIn("ilinkPill.innerHTML", DASH)


if __name__ == "__main__":
    unittest.main()
