from __future__ import annotations

import http.server
import json
import io
import os
import random
import stat
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from bridge import BridgeApp, make_server
from guard import GuardConfig, SendGuard
from ilink import (
    ILinkClient,
    ILinkConfig,
    ILinkError,
    ILinkNetworkError,
    ILinkStore,
    ILinkTransport,
    _mcp_get_json,
    handle_owner_command,
    main as ilink_main,
    redact_secrets,
    validate_base_url,
    validate_loopback_url,
    validate_qr_open_url,
)


class FakeClock:
    def __init__(self, initial: float = 1_700_000_000.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


class _MockILinkServer:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.qr_polls = 0
        self.qr_statuses = ["wait", "scaned", "confirmed"]
        self.qr_img_url = "https://ilink.invalid/qr/qr-abc-123"
        self.issued_token = "bot_tok_" + "mock_secret_123456"
        self.bot_id = "bot123@im.bot"
        self.owner_user_id = "owner1@im.wechat"
        self.updates_batches: list[dict] = []
        self.getupdates_requests: list[dict] = []
        self.getupdates_failures_remaining = 0
        self.redirect_next_post_to: str = ""
        self.sent_messages: list[dict] = []
        self.typing_calls: list[dict] = []
        self.getconfig_calls: list[dict] = []

        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a) -> None:
                pass

            def _send_json(self, code: int, obj: dict) -> None:
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                parsed = urllib.parse.urlsplit(self.path)
                if parsed.path == "/ilink/bot/get_bot_qrcode":
                    self._send_json(
                        200,
                        {
                            "qrcode": "qr-abc-123",
                            "qrcode_img_content": parent.qr_img_url,
                        },
                    )
                    return
                if parsed.path == "/ilink/bot/get_qrcode_status":
                    with parent.lock:
                        idx = min(parent.qr_polls, len(parent.qr_statuses) - 1)
                        st = parent.qr_statuses[idx]
                        parent.qr_polls += 1
                    if st == "confirmed":
                        self._send_json(
                            200,
                            {
                                "status": "confirmed",
                                "bot_token": parent.issued_token,
                                "ilink_bot_id": parent.bot_id,
                                "ilink_user_id": parent.owner_user_id,
                            },
                        )
                    else:
                        self._send_json(200, {"status": st})
                    return
                self._send_json(404, {"error": "not found"})

            def do_POST(self) -> None:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n)) if n > 0 else {}
                with parent.lock:
                    redir = parent.redirect_next_post_to
                    parent.redirect_next_post_to = ""
                if redir:
                    self.send_response(302)
                    self.send_header("Location", redir)
                    self.end_headers()
                    return
                auth = self.headers.get("Authorization") or ""
                if auth != f"Bearer {parent.issued_token}":
                    self._send_json(401, {"ret": -1, "errmsg": "unauthorized"})
                    return

                if self.path == "/ilink/bot/getupdates":
                    with parent.lock:
                        parent.getupdates_requests.append(body)
                        if parent.getupdates_failures_remaining > 0:
                            parent.getupdates_failures_remaining -= 1
                            self._send_json(503, {"ret": -1, "errmsg": "transient"})
                            return
                        if parent.updates_batches:
                            resp = parent.updates_batches.pop(0)
                        else:
                            resp = {
                                "ret": 0,
                                "msgs": [],
                                "get_updates_buf": body.get("get_updates_buf", ""),
                            }
                    self._send_json(200, resp)
                    return

                if self.path == "/ilink/bot/getconfig":
                    with parent.lock:
                        parent.getconfig_calls.append(body)
                    self._send_json(200, {"ret": 0, "typing_ticket": "ticket-xyz-1"})
                    return

                if self.path == "/ilink/bot/sendtyping":
                    with parent.lock:
                        parent.typing_calls.append(body)
                    self._send_json(200, {"ret": 0})
                    return

                if self.path == "/ilink/bot/sendmessage":
                    with parent.lock:
                        parent.sent_messages.append(body)
                    self._send_json(200, {"ret": 0})
                    return

                self._send_json(404, {"error": "not found"})

        self._srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()
        host, port = self._srv.server_address
        self.base_url = f"http://{host}:{port}"

    def close(self) -> None:
        self._srv.shutdown()
        self._srv.server_close()


class _MockMcpServer:
    def __init__(self, token: str) -> None:
        self.token = token
        self.requests: list[tuple[str, str]] = []
        self.redirect_target: str = ""
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a) -> None:
                pass

            def _send_json(self, code: int, obj: object) -> None:
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                auth = self.headers.get("Authorization") or ""
                parent.requests.append((self.path, auth))
                if auth != f"Bearer {parent.token}":
                    self._send_json(401, {"detail": "unauthorized"})
                    return
                if self.path == "/redirect-test":
                    self.send_response(302)
                    self.send_header("Location", parent.redirect_target)
                    self.end_headers()
                    return

                parsed = urllib.parse.urlsplit(self.path)
                if parsed.path == "/api/stats":
                    self._send_json(
                        200,
                        {"chats": 42, "messages": 1234, "contacts": 18, "shard_count": 3},
                    )
                    return
                if parsed.path == "/api/search":
                    q = urllib.parse.parse_qs(parsed.query).get("q", [""])[0]
                    leaked_sk = "sk-" + "secretkey1234567890"
                    leaked_bearer = "Bear" + "er " + "leak_tok_1234567890ab"
                    self._send_json(
                        200,
                        [
                            {
                                "time": "2026-01-02 10:00",
                                "sender": "Alice",
                                "content": f"Match for {q} token={leaked_sk} {leaked_bearer}",
                            }
                        ],
                    )
                    return
                if parsed.path.startswith("/api/dossier/"):
                    who = urllib.parse.unquote(parsed.path.split("/api/dossier/", 1)[1])
                    self._send_json(
                        200,
                        {
                            "found": True,
                            "window_days": 90,
                            "contact": {"nickname": who, "wxid": "contact_01"},
                            "relationship": {"dm_count": 15, "shared_group_count": 2},
                            "direct_messages": [
                                {"time": "2026-01-01", "sender": who, "content": "see you Friday"}
                            ],
                            "recalls": [{"id": 1}],
                        },
                    )
                    return
                if parsed.path == "/api/recalls":
                    qs_rec = urllib.parse.parse_qs(parsed.query)
                    chat_f = (qs_rec.get("chatroom") or [""])[0]
                    rec_rows = [
                        {
                            "time": "2026-01-02 09:30",
                            "session": "room_alpha@chatroom",
                            "sender": "Bob",
                            "content": "withdrawn note",
                        },
                        {
                            "time": "2026-01-02 09:31",
                            "session": "room_beta@chatroom",
                            "sender": "Eve",
                            "content": "other room secret",
                        },
                    ]
                    if chat_f:
                        rec_rows = [r for r in rec_rows if chat_f in r["session"]]
                    self._send_json(200, {"recalls": rec_rows})
                    return
                if parsed.path == "/api/unread":
                    self._send_json(
                        200,
                        {
                            "total_unread_messages": 3,
                            "sessions": [
                                {
                                    "username": "contact_alice",
                                    "display_name": "Alice",
                                    "unread_count": 3,
                                    "recent_messages": [
                                        {"sender": "Alice", "content": "Are you free at 4pm?"}
                                    ],
                                }
                            ],
                        },
                    )
                    return
                if parsed.path == "/api/open-loops":
                    self._send_json(
                        200,
                        {
                            "window_days": 14,
                            "items": [
                                {
                                    "kind": "unanswered_question",
                                    "session_display_name": "Alice",
                                    "speaker": "Alice",
                                    "text": "Can you send the invoice?",
                                }
                            ],
                            "summary": {
                                "total": 1,
                                "unanswered_questions": 1,
                                "group_mentions": 0,
                                "my_commitments": 0,
                                "their_commitments": 0,
                            },
                        },
                    )
                    return
                if parsed.path == "/api/index/search":
                    q = urllib.parse.parse_qs(parsed.query).get("q", [""])[0]
                    if q == "fallback_only":
                        self._send_json(200, {"available": True, "results": []})
                        return
                    self._send_json(
                        200,
                        {
                            "available": True,
                            "mode": "hybrid",
                            "results": [
                                {
                                    "source_kind": "file",
                                    "title": "Budget.pdf",
                                    "text": f"Semantic match for {q}",
                                }
                            ],
                        },
                    )
                    return
                if parsed.path == "/api/sessions/resolve":
                    q = urllib.parse.parse_qs(parsed.query).get("q", [""])[0]
                    if q == "ambig":
                        self._send_json(
                            200,
                            {
                                "found": True,
                                "ambiguous": True,
                                "session": None,
                                "candidates": [
                                    {"username": "u_a", "display_name": "Design Group A"},
                                    {"username": "u_b", "display_name": "Design Group B"},
                                ],
                            },
                        )
                        return
                    if q == "missing":
                        self._send_json(200, {"found": False, "ambiguous": False, "candidates": []})
                        return
                    self._send_json(
                        200,
                        {
                            "found": True,
                            "ambiguous": False,
                            "session": "group_eng@chatroom",
                            "display_name": "Eng Team",
                        },
                    )
                    return
                if parsed.path == "/api/chats/group_eng%40chatroom/messages":
                    self._send_json(
                        200,
                        {
                            "total": 42,
                            "messages": [
                                {"time": "2026-12-09 09:00", "sender": "Alice", "content": "Ship v0.6.0 today"},
                                {"time": "2026-12-09 09:05", "sender": "Bob", "content": "PR is green"},
                            ],
                        },
                    )
                    return
                self._send_json(404, {"detail": "not found"})

        self._srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()
        host, port = self._srv.server_address
        self.base_url = f"http://{host}:{port}"

    def close(self) -> None:
        self._srv.shutdown()
        self._srv.server_close()


class TestILink(unittest.TestCase):
    def _http(
        self, base_url: str, method: str, path: str, body: dict | None = None
    ) -> tuple[int, dict | list | str]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(base_url + path, data=data, method=method)
        if body is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                raw = resp.read().decode("utf-8")
                ct = (resp.headers.get("Content-Type") or "").lower()
                return resp.status, json.loads(raw) if "application/json" in ct else raw
        except urllib.error.HTTPError as err:
            try:
                raw = err.read().decode("utf-8")
                try:
                    return err.code, json.loads(raw)
                except Exception:
                    return err.code, raw
            finally:
                err.close()

    def test_ssrf_loopback_validation(self) -> None:
        for valid in (
            "http://127.0.0.1:8300",
            "http://localhost:8300/",
            "http://[::1]:8300",
            "https://127.0.0.1:8443/prefix",
        ):
            out = validate_loopback_url(valid)
            self.assertTrue(out.startswith("http"))
            cfg = ILinkConfig(mcp_api_url=valid)
            self.assertEqual(cfg.mcp_api_url, out)

        for bad in (
            "http://169.254.169.254/latest/meta-data",
            "https://example.com/api",
            "http://0.0.0.0:8300",
            "http://10.0.0.5:8300",
            "http://127.0.0.2:8300",
            "http://evil.localhost:8300",
            "http://127.0.0.1@evil.com:8300",
            "file:///etc/passwd",
            "http://127.0.0.1:8300?q=1",
            "http://[::1]",
        ):
            if bad == "http://[::1]":
                # Valid IPv6 loopback without port should succeed
                self.assertEqual(validate_loopback_url(bad), "http://[::1]")
                continue
            with self.assertRaises(ValueError, msg=f"expected rejection for {bad!r}"):
                ILinkConfig(mcp_api_url=bad)
            with self.assertRaises(ValueError, msg=f"expected env rejection for {bad!r}"):
                ILinkConfig.from_env({"ILINK_MCP_API_URL": bad})

    def test_qr_login_0600_token_cursor_backoff_and_context_token(self) -> None:
        mock = _MockILinkServer()
        sleeps: list[float] = []
        try:
            with tempfile.TemporaryDirectory() as tmp:
                token_path = Path(tmp) / "ilink-token.json"
                db_path = Path(tmp) / "ilink-state.sqlite"
                cfg = ILinkConfig(
                    base_url=mock.base_url,
                    token_file=str(token_path),
                    state_db_path=str(db_path),
                    poll_timeout_seconds=5.0,
                    backoff_base_seconds=0.25,
                    backoff_max_seconds=1.0,
                    max_poll_retries=2,
                )
                client = ILinkClient(cfg, sleep_fn=sleeps.append)
                try:
                    qr = client.start_qr_login()
                    self.assertEqual(qr["qrcode"], "qr-abc-123")
                    self.assertIn("qrcode_img_content", qr)

                    self.assertEqual(client.poll_qr_status()["status"], "wait")
                    self.assertFalse(token_path.exists())
                    self.assertEqual(client.poll_qr_status()["status"], "scaned")
                    confirmed = client.poll_qr_status()
                    self.assertEqual(confirmed["status"], "confirmed")

                    self.assertTrue(client.is_authenticated)
                    self.assertTrue(token_path.is_file())
                    if os.name != "nt":
                        self.assertEqual(stat.S_IMODE(os.stat(token_path).st_mode), 0o600)
                        self.assertEqual(stat.S_IMODE(os.stat(db_path).st_mode), 0o600)

                    # Cursor advancement & context_token caching
                    mock.updates_batches.append(
                        {
                            "ret": 0,
                            "get_updates_buf": "cur-1",
                            "msgs": [
                                {
                                    "from_user_id": "owner1@im.wechat",
                                    "context_token": "ctx-alpha-99",
                                    "message_type": 1,
                                    "item_list": [{"type": 1, "text_item": {"text": "hi"}}],
                                }
                            ],
                        }
                    )
                    mock.updates_batches.append(
                        {"ret": 0, "get_updates_buf": "cur-2", "msgs": []}
                    )
                    mock.getupdates_failures_remaining = 2  # fails twice -> retries -> succeeds

                    u1 = client.get_updates()
                    self.assertEqual(len(u1["msgs"]), 1)
                    self.assertEqual(sleeps, [0.25, 0.5])
                    self.assertEqual(client.get_context_token("owner1@im.wechat"), "ctx-alpha-99")

                    # Send typing + reply using cached context_token
                    client.send_typing("owner1@im.wechat")
                    self.assertEqual(len(mock.getconfig_calls), 1)
                    self.assertEqual(mock.typing_calls[0]["typing_ticket"], "ticket-xyz-1")

                    client.send_text("owner1@im.wechat", "pong")
                    sent_msg = mock.sent_messages[-1]["msg"]
                    self.assertEqual(sent_msg["to_user_id"], "owner1@im.wechat")
                    self.assertEqual(sent_msg["context_token"], "ctx-alpha-99")
                    self.assertEqual(sent_msg["item_list"][0]["text_item"]["text"], "pong")
                finally:
                    client.close()

                # New client instance restores token, cursor, and context_token from disk
                client2 = ILinkClient(cfg, sleep_fn=sleeps.append)
                try:
                    self.assertEqual(client2.bot_token, mock.issued_token)
                    self.assertEqual(client2.get_context_token("owner1@im.wechat"), "ctx-alpha-99")
                    u2 = client2.get_updates()
                    self.assertEqual(u2["get_updates_buf"], "cur-2")
                    self.assertEqual(mock.getupdates_requests[-1]["get_updates_buf"], "cur-1")

                    # Exhausting retries raises ILinkNetworkError with bounded backoff
                    sleeps.clear()
                    mock.getupdates_failures_remaining = 5
                    with self.assertRaises(ILinkNetworkError):
                        client2.get_updates()
                    self.assertEqual(sleeps, [0.25, 0.5])
                finally:
                    client2.close()
        finally:
            mock.close()

    def test_quarantine_prompt_injection_and_host_approve_reject(self) -> None:
        mock_ilink = _MockILinkServer()
        mcp_tok = "mcp_tok_" + "local_secret_987"
        mock_mcp = _MockMcpServer(mcp_tok)
        clk = FakeClock()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                db_path = Path(tmp) / "bridge.sqlite"
                tok_path = Path(tmp) / "token.json"
                ilink_cfg = ILinkConfig(
                    base_url=mock_ilink.base_url,
                    token_file=str(tok_path),
                    state_db_path=str(db_path),
                    mcp_api_url=mock_mcp.base_url,
                    mcp_api_token=mcp_tok,
                    max_reply_len=400,
                )
                ilink_store = ILinkStore(str(db_path), clock=clk)
                ilink_client = ILinkClient(ilink_cfg, store=ilink_store, clock=clk)
                ilink_client.save_token(
                    mock_ilink.issued_token,
                    ilink_bot_id=mock_ilink.bot_id,
                    ilink_user_id=mock_ilink.owner_user_id,
                )

                # Even with require_allowlist=False, unknown iLink senders MUST stay quarantined
                guard = SendGuard(
                    GuardConfig(
                        allowed_targets=(),
                        require_allowlist=False,
                        min_target_interval=0.0,
                        min_global_interval=0.0,
                        reply_delay_min=0.0,
                        reply_delay_max=0.0,
                        reply_delay_cap=0.0,
                        state_file=str(db_path),
                    ),
                    clock=clk,
                    local_time_fn=time.gmtime,
                    rng=random.Random(1),
                )
                app = BridgeApp(
                    guard=guard,
                    sender=ILinkTransport(client=ilink_client),
                    rules_loader=lambda: {"default_reply": "echo: {text}"},
                    ilink_config=ilink_cfg,
                    ilink_store=ilink_store,
                    ilink_client=ilink_client,
                    log_fn=lambda _m: None,
                )
                srv = make_server("127.0.0.1", 0, app=app)
                t = threading.Thread(target=srv.serve_forever, daemon=True)
                t.start()
                host, port = srv.server_address
                base_url = f"http://{host}:{port}"
                try:
                    # Unknown sender attempts prompt-injection / self-approve / MCP query
                    attempts = [
                        "approve me",
                        "/approve",
                        "/stats",
                        "/search secret " + ("x" * 160),
                    ]
                    mock_ilink.updates_batches.append(
                        {
                            "ret": 0,
                            "get_updates_buf": "c1",
                            "msgs": [
                                {
                                    "from_user_id": "stranger@im.wechat",
                                    "from_user_name": "Stranger",
                                    "context_token": "ctx-stranger-1",
                                    "message_type": 1,
                                    "item_list": [{"type": 1, "text_item": {"text": body}}],
                                }
                                for body in attempts
                            ],
                        }
                    )
                    results = app.poll_ilink_once()
                    self.assertEqual(len(results), 4)
                    self.assertTrue(all(r.get("quarantined") is True for r in results))
                    self.assertTrue(app.wait_idle(timeout=2.0))
                    # CRITICAL: no MCP queries and no outbound replies!
                    self.assertEqual(mock_mcp.requests, [])
                    self.assertEqual(mock_ilink.sent_messages, [])

                    # Listed via GET /ilink/pending
                    code, pending = self._http(base_url, "GET", "/ilink/pending")
                    self.assertEqual(code, 200)
                    self.assertEqual(len(pending), 1)
                    self.assertEqual(pending[0]["sender_id"], "stranger@im.wechat")
                    self.assertEqual(pending[0]["status"], "pending")
                    self.assertEqual(pending[0]["message_count"], 4)
                    self.assertLessEqual(len(pending[0]["last_preview"]), 120)
                    self.assertTrue(pending[0]["last_preview"].endswith("..."))

                    # Host-only approve via POST /ilink/approve
                    code, appr = self._http(
                        base_url,
                        "POST",
                        "/ilink/approve",
                        {"sender_id": "stranger@im.wechat"},
                    )
                    self.assertEqual(code, 200)
                    self.assertEqual(appr["sender"]["status"], "approved")
                    self.assertIn(
                        "stranger@im.wechat", appr["guard_status"]["config"]["allowed_targets"]
                    )
                    self.assertTrue(
                        guard.is_target_allowlisted(
                            "stranger@im.wechat", include_implicit_filehelper=False
                        )
                    )

                    # Now approved sender can execute /stats & /search & /dossier & /recalls
                    mock_ilink.updates_batches.append(
                        {
                            "ret": 0,
                            "get_updates_buf": "c2",
                            "msgs": [
                                {
                                    "from_user_id": "stranger@im.wechat",
                                    "context_token": "ctx-stranger-2",
                                    "message_type": 1,
                                    "item_list": [{"type": 1, "text_item": {"text": "/stats"}}],
                                }
                            ],
                        }
                    )
                    res_stats = app.poll_ilink_once()
                    self.assertTrue(res_stats[0]["delivered"])
                    self.assertIn("chats=42", res_stats[0]["reply"])
                    self.assertEqual(
                        mock_ilink.sent_messages[-1]["msg"]["context_token"], "ctx-stranger-2"
                    )

                    # /search redacts leaked secrets from MCP output
                    res_search = handle_owner_command(
                        "stranger@im.wechat",
                        "/search dinner",
                        config=ilink_cfg,
                        guard=guard,
                        client=ilink_client,
                        store=ilink_store,
                    )
                    self.assertTrue(res_search["delivered"])
                    self.assertIn("[REDACTED]", res_search["reply"])
                    self.assertNotIn("secretkey1234567890", res_search["reply"])
                    self.assertNotIn("leak_tok_1234567890ab", res_search["reply"])

                    # /dossier and /recalls
                    res_dossier = handle_owner_command(
                        "stranger@im.wechat",
                        "/dossier Alice",
                        config=ilink_cfg,
                        guard=guard,
                        client=ilink_client,
                        store=ilink_store,
                    )
                    self.assertTrue(res_dossier["delivered"])
                    self.assertIn("Dossier: Alice", res_dossier["reply"])

                    # 4th rapid query in same minute is blocked by SendGuard quota
                    res_recalls_blocked = handle_owner_command(
                        "stranger@im.wechat",
                        "/recalls",
                        config=ilink_cfg,
                        guard=guard,
                        client=ilink_client,
                        store=ilink_store,
                    )
                    self.assertFalse(res_recalls_blocked["delivered"])
                    self.assertEqual(res_recalls_blocked["guard_code"], "quota_exceeded")

                    # Advance past 60s window and /recalls succeeds
                    clk.advance(65.0)
                    res_recalls = handle_owner_command(
                        "stranger@im.wechat",
                        "/recalls",
                        config=ilink_cfg,
                        guard=guard,
                        client=ilink_client,
                        store=ilink_store,
                    )
                    self.assertTrue(res_recalls["delivered"])
                    self.assertIn("withdrawn note", res_recalls["reply"])

                    # Reject / block a bad sender -> stays blocked on subsequent messages
                    mock_ilink.updates_batches.append(
                        {
                            "ret": 0,
                            "get_updates_buf": "c3",
                            "msgs": [
                                {
                                    "from_user_id": "spam@im.wechat",
                                    "message_type": 1,
                                    "item_list": [{"type": 1, "text_item": {"text": "buy now"}}],
                                }
                            ],
                        }
                    )
                    app.poll_ilink_once()
                    code, rej = self._http(
                        base_url, "POST", "/ilink/reject", {"sender_id": "spam@im.wechat"}
                    )
                    self.assertEqual(code, 200)
                    self.assertEqual(rej["sender"]["status"], "blocked")

                    # Another message from blocked sender keeps status=blocked
                    mock_ilink.updates_batches.append(
                        {
                            "ret": 0,
                            "get_updates_buf": "c4",
                            "msgs": [
                                {
                                    "from_user_id": "spam@im.wechat",
                                    "message_type": 1,
                                    "item_list": [{"type": 1, "text_item": {"text": "/stats"}}],
                                }
                            ],
                        }
                    )
                    blk_res = app.poll_ilink_once()
                    self.assertTrue(blk_res[0]["quarantined"])
                    self.assertEqual(blk_res[0]["status"], "blocked")

                    # ILinkTransport refuses draft_only=True safely
                    tr = ILinkTransport(client=ilink_client)
                    before_count = len(mock_ilink.sent_messages)
                    ok_draft, msg_draft = tr("stranger@im.wechat", "hi", draft_only=True)
                    self.assertFalse(ok_draft)
                    self.assertIn("draft_only", msg_draft)
                    self.assertEqual(len(mock_ilink.sent_messages), before_count)
                finally:
                    srv.shutdown()
                    srv.server_close()
                    app.shutdown()
                    ilink_client.close()
                    ilink_store.close()
                    guard.close()

                # Verify SQLite persistence across reopen
                guard2 = SendGuard(GuardConfig(state_file=str(db_path)))
                try:
                    self.assertTrue(
                        guard2.is_target_allowlisted(
                            "stranger@im.wechat", include_implicit_filehelper=False
                        )
                    )
                    self.assertFalse(guard2.is_target_allowlisted("spam@im.wechat"))
                finally:
                    guard2.close()
        finally:
            mock_mcp.close()
            mock_ilink.close()

    def test_mcp_redirect_blocked_and_secret_redaction(self) -> None:
        mcp_tok = "tok_" + "redirect_123"
        mock_mcp = _MockMcpServer(mcp_tok)
        mock_mcp.redirect_target = "http://169.254.169.254/latest"
        try:
            cfg = ILinkConfig(mcp_api_url=mock_mcp.base_url, mcp_api_token=mcp_tok)
            guard = SendGuard(
                GuardConfig(allowed_targets=("owner@im.wechat",), require_allowlist=True)
            )
            try:
                # 302 redirect from loopback MCP server to external/metadata IP must be blocked
                status_code, err_payload = _mcp_get_json(cfg, "/redirect-test")
                self.assertEqual(status_code, 302)
                self.assertEqual(err_payload, {})

                # Standalone handle_owner_command refuses non-allowlisted sender & filehelper implicit fallback
                for bad_sender in ("unapproved@im.wechat", "filehelper"):
                    res = handle_owner_command(
                        bad_sender,
                        "/stats",
                        config=cfg,
                        guard=guard,
                        send_reply=False,
                    )
                    self.assertFalse(res["handled"])
                    self.assertFalse(res["authorized"])

                # Secret redaction scrubs bearer tokens, API keys, and kv tokens
                sample = (
                    "Authorization: Bear" + "er " + "abc1234567890xyz "
                    "sk-" + "1234567890abcdefg "
                    "bot_token=secret123"
                )
                cleaned = redact_secrets(sample, extra_secrets=("my_runtime_secret",))
                self.assertNotIn("abc1234567890xyz", cleaned)
                self.assertNotIn("1234567890abcdefg", cleaned)
                self.assertNotIn("secret123", cleaned)
            finally:
                guard.close()
        finally:
            mock_mcp.close()

    def test_base_url_validation_and_redirect_blocking(self) -> None:
        # Allowed: remote https and loopback http/https
        for ok_url in (
            "https://ilinkai.weixin.qq.com",
            "http://127.0.0.1:8080",
            "http://localhost:8080",
            "http://[::1]:8080",
        ):
            self.assertTrue(validate_base_url(ok_url).startswith("http"))

        # Rejected: remote http, userinfo, query, fragment
        for bad_url in (
            "http://ilinkai.weixin.qq.com",
            "https://user:pass@ilinkai.weixin.qq.com",
            "https://ilinkai.weixin.qq.com?q=1",
            "https://ilinkai.weixin.qq.com#frag",
            "file:///tmp/x",
        ):
            with self.assertRaises(ValueError, msg=f"expected rejection for {bad_url!r}"):
                validate_base_url(bad_url)
            with self.assertRaises(ValueError):
                ILinkConfig.from_env({"ILINK_BASE_URL": bad_url})

        # Token file baseurl & poll_qr_status baseurl validation
        with tempfile.TemporaryDirectory() as tmp:
            tok_file = Path(tmp) / "tok.json"
            tok_file.write_text(
                json.dumps(
                    {
                        "bot_token": "tok_abc123",
                        "baseurl": "http://remote.attacker.invalid",
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                ILinkClient(ILinkConfig(token_file=str(tok_file)))

        # poll_qr_status rejects invalid baseurl from server
        mock_ilink = _MockILinkServer()
        target_leaks: list[str] = []

        class SinkHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a) -> None:
                pass

            def do_POST(self) -> None:
                target_leaks.append(self.headers.get("Authorization") or "")
                self.send_response(200)
                self.end_headers()

            def do_GET(self) -> None:
                target_leaks.append(self.headers.get("Authorization") or "")
                self.send_response(200)
                self.end_headers()

        sink_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), SinkHandler)
        threading.Thread(target=sink_srv.serve_forever, daemon=True).start()
        sink_host, sink_port = sink_srv.server_address
        try:
            cfg = ILinkConfig(base_url=mock_ilink.base_url)
            client = ILinkClient(cfg)
            try:
                client.save_token(mock_ilink.issued_token)
                with self.assertRaises(ValueError):
                    client.save_token("tok_2", baseurl="http://remote.attacker.invalid")

                # poll_qr_status rejects invalid baseurl from server
                mock_ilink.qr_statuses = ["confirmed"]
                mock_ilink.qr_polls = 0
                orig_do_get = mock_ilink._srv.RequestHandlerClass.do_GET

                def _bad_qr_get(handler_self) -> None:
                    parsed = urllib.parse.urlsplit(handler_self.path)
                    if parsed.path == "/ilink/bot/get_qrcode_status":
                        handler_self._send_json(
                            200,
                            {
                                "status": "confirmed",
                                "bot_token": mock_ilink.issued_token,
                                "baseurl": "http://remote.attacker.invalid",
                            },
                        )
                        return
                    orig_do_get(handler_self)

                mock_ilink._srv.RequestHandlerClass.do_GET = _bad_qr_get  # type: ignore[method-assign]
                try:
                    with self.assertRaises(ValueError):
                        client.poll_qr_status(qrcode="qr-bad-base")
                finally:
                    mock_ilink._srv.RequestHandlerClass.do_GET = orig_do_get  # type: ignore[method-assign]

                # 302 redirect in _request_json must be blocked and never leak Authorization
                mock_ilink.redirect_next_post_to = f"http://{sink_host}:{sink_port}/leak"
                with self.assertRaises(ILinkError) as ctx:
                    client.send_text("owner1@im.wechat", "hello")
                self.assertIn("302", str(ctx.exception))
                self.assertEqual(target_leaks, [])
            finally:
                client.close()
        finally:
            sink_srv.shutdown()
            sink_srv.server_close()
            mock_ilink.close()

    def test_backoff_overflow_guard_and_post_batch_cursor(self) -> None:
        mock_ilink = _MockILinkServer()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                db_path = Path(tmp) / "poll.sqlite"
                cfg = ILinkConfig(
                    base_url=mock_ilink.base_url,
                    state_db_path=str(db_path),
                    backoff_base_seconds=0.5,
                    backoff_max_seconds=30.0,
                )
                client = ILinkClient(cfg)
                client.save_token(mock_ilink.issued_token)

                # Extended outage must never raise OverflowError
                client.consecutive_poll_errors = 5000
                self.assertEqual(client.next_backoff_seconds(), 30.0)
                self.assertEqual(client.next_backoff_seconds(attempt=5000), 30.0)

                # Post-batch cursor commit: if handle_ilink_message fails mid-batch, cursor does NOT advance
                guard = SendGuard(GuardConfig(state_file=str(db_path)))
                app = BridgeApp(
                    guard=guard,
                    ilink_config=cfg,
                    ilink_client=client,
                    start_worker=False,
                    log_fn=lambda _m: None,
                )
                try:
                    mock_ilink.updates_batches.append(
                        {
                            "ret": 0,
                            "get_updates_buf": "cur-should-not-commit",
                            "msgs": [
                                {
                                    "from_user_id": "u1@im.wechat",
                                    "message_type": 1,
                                    "item_list": [{"type": 1, "text_item": {"text": "hi"}}],
                                }
                            ],
                        }
                    )
                    orig_handler = app.handle_ilink_message
                    app.handle_ilink_message = lambda _m: (_ for _ in ()).throw(RuntimeError("boom"))  # type: ignore[method-assign]
                    with self.assertRaises(RuntimeError):
                        app.poll_ilink_once()
                    self.assertEqual(app.ilink_store.get_sync_cursor(), "")

                    # When processing succeeds, cursor commits after the batch
                    app.handle_ilink_message = orig_handler  # type: ignore[method-assign]
                    mock_ilink.updates_batches.append(
                        {
                            "ret": 0,
                            "get_updates_buf": "cur-committed-1",
                            "msgs": [
                                {
                                    "from_user_id": "u1@im.wechat",
                                    "message_type": 1,
                                    "item_list": [{"type": 1, "text_item": {"text": "hi"}}],
                                }
                            ],
                        }
                    )
                    res = app.poll_ilink_once()
                    self.assertEqual(len(res), 1)
                    self.assertEqual(app.ilink_store.get_sync_cursor(), "cur-committed-1")
                finally:
                    app.shutdown()
                    client.close()
                    guard.close()

                # Verify start_ilink_poller=True initializes ilink_client even with non-ilink transport
                app_poll = BridgeApp(
                    ilink_config=cfg,
                    start_ilink_poller=True,
                    start_worker=False,
                    log_fn=lambda _m: None,
                )
                try:
                    self.assertIsNotNone(app_poll.ilink_client)
                    self.assertIsNotNone(app_poll._ilink_thread)
                finally:
                    app_poll.shutdown()
        finally:
            mock_ilink.close()


    def test_qr_login_cli_human_json_and_open_safety(self) -> None:
        import types
        import ilink as ilink_mod

        self.assertEqual(
            validate_qr_open_url("HTTPS://ilink.invalid/qr/abc?t=1#frag"),
            "HTTPS://ilink.invalid/qr/abc?t=1#frag",
        )
        for bad_url in (
            "",
            "   ",
            "http://ilink.invalid/qr",
            "file:///etc/passwd",
            "javascript:alert(1)",
            "https://user@ilink.invalid/qr",
            "https://user:pass@ilink.invalid/qr",
            "https://ilink.invalid/qr\n\x1b[31m",
            "https://ilink.invalid/qr\tX",
            "https://ilink.invalid/qr\x9b31m",
            "https://ilink.invalid:99999/qr",
            "https://ilink.invalid:notaport/qr",
        ):
            with self.assertRaises(ValueError):
                validate_qr_open_url(bad_url)

        # CLI argument validation & --help return exit codes cleanly (never raises SystemExit)
        with mock.patch("sys.stdout", io.StringIO()) as help_out:
            self.assertEqual(ilink_main(["--help"]), 0)
            self.assertIn("qr-login", help_out.getvalue())
            self.assertEqual(ilink_main(["-h"]), 0)
            self.assertEqual(ilink_main(["qr-login", "--help"]), 0)

        with mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(ilink_main(["qr-login", "--bogus"]), 2)
            self.assertEqual(ilink_main(["qr-login", "--js"]), 2)
            self.assertEqual(ilink_main(["status", "extra"]), 2)
            self.assertEqual(ilink_main(["unknown-subcmd"]), 2)

        mock_ilink = _MockILinkServer()
        orig_qr_url = mock_ilink.qr_img_url
        try:
            def _make_time_stub() -> types.SimpleNamespace:
                now = [0.0]

                def _mono() -> float:
                    return now[0]

                def _sleep(sec: float) -> None:
                    now[0] += float(sec)

                return types.SimpleNamespace(monotonic=_mono, sleep=_sleep)

            with tempfile.TemporaryDirectory() as tmp:
                # 1. Human mode deduplicates repeated status updates, strips ESC/C1 control seqs, hides bot_token
                mock_ilink.qr_polls = 0
                mock_ilink.qr_statuses = [
                    "wait\x1b[31m",
                    "wait",
                    "scaned",
                    "scaned\x9b0m",
                    "confirmed",
                ]
                tok1 = Path(tmp) / "tok-human.json"
                env1 = {
                    "ILINK_BASE_URL": mock_ilink.base_url,
                    "ILINK_TOKEN_FILE": str(tok1),
                    "ILINK_STATE_DB": str(Path(tmp) / "state1.sqlite"),
                }
                stdout_buf = io.StringIO()
                stderr_buf = io.StringIO()
                with (
                    mock.patch.dict(os.environ, env1, clear=False),
                    mock.patch.object(ilink_mod, "time", _make_time_stub()),
                    mock.patch("sys.stdout", stdout_buf),
                    mock.patch("sys.stderr", stderr_buf),
                ):
                    rc = ilink_main(["qr-login"])
                self.assertEqual(rc, 0)
                out = stdout_buf.getvalue()
                self.assertNotIn("\x1b", out)
                self.assertNotIn("\x9b", out)
                self.assertIn("https://ilink.invalid/qr/qr-abc-123", out)
                self.assertEqual(out.count("QR login status: wait"), 2)  # wait[31m and wait differ cleanly without ESC
                self.assertEqual(out.count("QR login status: scaned"), 2)
                self.assertEqual(out.count("QR login status: confirmed"), 1)
                if ilink_mod.sys.platform == "win32":
                    self.assertIn('$env:BRIDGE_TRANSPORT="ilink"', out)
                    self.assertIn(r"python src\bridge.py", out)
                else:
                    self.assertIn("BRIDGE_TRANSPORT=ilink", out)
                self.assertNotIn(mock_ilink.issued_token, out)
                self.assertNotIn(mock_ilink.issued_token, stderr_buf.getvalue())
                self.assertTrue(tok1.exists())

                # Verify Windows PowerShell next-step hint explicitly (cross-platform test)
                stdout_win = io.StringIO()
                with (
                    mock.patch.dict(os.environ, env1, clear=False),
                    mock.patch.object(ilink_mod, "time", _make_time_stub()),
                    mock.patch.object(
                        ILinkClient,
                        "start_qr_login",
                        return_value={
                            "qrcode": "qr-abc-123",
                            "qrcode_img_content": "https://ilink.invalid/qr/qr-abc-123",
                        },
                    ),
                    mock.patch.object(
                        ILinkClient,
                        "poll_qr_status",
                        return_value={"status": "confirmed"},
                    ),
                    mock.patch.object(ilink_mod.sys, "platform", "win32"),
                    mock.patch("sys.stdout", stdout_win),
                ):
                    rc_win = ilink_main(["qr-login"])
                self.assertEqual(rc_win, 0)
                win_out = stdout_win.getvalue()
                self.assertIn('$env:BRIDGE_TRANSPORT="ilink";', win_out)
                self.assertIn(f'$env:ILINK_TOKEN_FILE="{tok1}";', win_out)
                self.assertIn(r"python src\bridge.py", win_out)
                self.assertNotIn("python3 src/bridge.py", win_out)

                # Verify deduplication on identical human status lines
                mock_ilink.qr_polls = 0
                mock_ilink.qr_statuses = ["wait", "wait", "scaned", "scaned", "confirmed"]
                stdout_dedup = io.StringIO()
                with (
                    mock.patch.dict(os.environ, env1, clear=False),
                    mock.patch.object(ilink_mod, "time", _make_time_stub()),
                    mock.patch("sys.stdout", stdout_dedup),
                ):
                    rc_dedup = ilink_main(["qr-login"])
                self.assertEqual(rc_dedup, 0)
                self.assertEqual(stdout_dedup.getvalue().count("QR login status: wait"), 1)
                self.assertEqual(stdout_dedup.getvalue().count("QR login status: scaned"), 1)

                # 2a. --json without --open emits pure NDJSON without 'opened'
                mock_ilink.qr_polls = 0
                mock_ilink.qr_statuses = ["wait", "confirmed"]
                tok2a = Path(tmp) / "tok-json-noopen.json"
                env2a = {
                    "ILINK_BASE_URL": mock_ilink.base_url,
                    "ILINK_TOKEN_FILE": str(tok2a),
                    "ILINK_STATE_DB": str(Path(tmp) / "state2a.sqlite"),
                }
                stdout_noopen = io.StringIO()
                with (
                    mock.patch.dict(os.environ, env2a, clear=False),
                    mock.patch.object(ilink_mod, "time", _make_time_stub()),
                    mock.patch("sys.stdout", stdout_noopen),
                ):
                    self.assertEqual(ilink_main(["qr-login", "--json"]), 0)
                noopen_lines = [
                    json.loads(line)
                    for line in stdout_noopen.getvalue().strip().splitlines()
                    if line.strip()
                ]
                self.assertEqual(noopen_lines[0]["qrcode"], "qr-abc-123")
                self.assertNotIn("opened", noopen_lines[0])

                # 2b. --json --open reports opened=False when browser launch fails
                mock_ilink.qr_polls = 0
                mock_ilink.qr_statuses = ["wait", "confirmed"]
                tok2 = Path(tmp) / "tok-json.json"
                env2 = {
                    "ILINK_BASE_URL": mock_ilink.base_url,
                    "ILINK_TOKEN_FILE": str(tok2),
                    "ILINK_STATE_DB": str(Path(tmp) / "state2.sqlite"),
                }
                stdout_json = io.StringIO()
                mock_web = types.SimpleNamespace(open=mock.Mock(return_value=False))
                with (
                    mock.patch.dict(os.environ, env2, clear=False),
                    mock.patch.object(ilink_mod, "time", _make_time_stub()),
                    mock.patch.object(ilink_mod, "webbrowser", mock_web),
                    mock.patch("sys.stdout", stdout_json),
                ):
                    rc_json = ilink_main(["qr-login", "--json", "--open"])
                self.assertEqual(rc_json, 0)
                mock_web.open.assert_called_once_with("https://ilink.invalid/qr/qr-abc-123")
                ndjson_lines = [
                    json.loads(line)
                    for line in stdout_json.getvalue().strip().splitlines()
                    if line.strip()
                ]
                self.assertEqual(ndjson_lines[0]["opened"], False)
                self.assertEqual([x.get("status") for x in ndjson_lines[1:]], ["wait", "confirmed"])

                # 3. --open refuses non-HTTPS, empty, and control-char URLs cleanly in fresh env
                for idx, bad_scheme_url in enumerate(
                    ("", "file:///etc/passwd", "javascript:alert(1)", "https://ilink.invalid/qr\x1b[31m")
                ):
                    mock_ilink.qr_polls = 0
                    mock_ilink.qr_img_url = bad_scheme_url
                    fresh_env = {
                        "ILINK_BASE_URL": mock_ilink.base_url,
                        "ILINK_TOKEN_FILE": str(Path(tmp) / f"tok-bad-{idx}.json"),
                        "ILINK_STATE_DB": str(Path(tmp) / f"state-bad-{idx}.sqlite"),
                    }
                    out_bad = io.StringIO()
                    err_bad = io.StringIO()
                    mock_web_bad = types.SimpleNamespace(open=mock.Mock())
                    with (
                        mock.patch.dict(os.environ, fresh_env, clear=False),
                        mock.patch.object(ilink_mod, "webbrowser", mock_web_bad),
                        mock.patch("sys.stdout", out_bad),
                        mock.patch("sys.stderr", err_bad),
                    ):
                        rc_bad = ilink_main(["qr-login", "--open"])
                    self.assertEqual(rc_bad, 1)
                    self.assertEqual(out_bad.getvalue(), "")
                    mock_web_bad.open.assert_not_called()
                    self.assertIn("Refusing to open QR URL:", err_bad.getvalue())
                    self.assertNotIn("\x1b", err_bad.getvalue())
        finally:
            mock_ilink.qr_img_url = orig_qr_url
            mock_ilink.close()

    def test_owner_mobile_assistant_v2_commands_and_dossier_schema(self) -> None:
        mcp_tok = "tok_" + "assistant_v2"
        mock_mcp = _MockMcpServer(mcp_tok)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                db_path = Path(tmp) / "assistant.sqlite"
                cfg = ILinkConfig(mcp_api_url=mock_mcp.base_url, mcp_api_token=mcp_tok)
                guard = SendGuard(
                    GuardConfig(
                        allowed_targets=("owner@im.wechat",),
                        require_allowlist=True,
                        state_file=str(db_path),
                    )
                )
                try:
                    # /help works offline without touching MCP
                    r_help = handle_owner_command(
                        "owner@im.wechat",
                        "/help",
                        config=cfg,
                        guard=guard,
                        send_reply=False,
                    )
                    self.assertTrue(r_help["handled"])
                    self.assertIn("/open-loops", r_help["reply"])
                    self.assertIn("/unread", r_help["reply"])
                    self.assertIn("/summary", r_help["reply"])
                    self.assertIn("/find", r_help["reply"])

                    # /unread
                    r_unread = handle_owner_command(
                        "owner@im.wechat",
                        "/unread 5",
                        config=cfg,
                        guard=guard,
                        send_reply=False,
                    )
                    self.assertTrue(r_unread["handled"])
                    self.assertIn("Unread (1 chats, 3 msgs)", r_unread["reply"])
                    self.assertIn("Alice (3)", r_unread["reply"])

                    # /recalls <chat> passes chatroom= filter and excludes unrelated rooms
                    r_rec_flt = handle_owner_command(
                        "owner@im.wechat",
                        "/recalls room_alpha@chatroom",
                        config=cfg,
                        guard=guard,
                        send_reply=False,
                    )
                    self.assertTrue(r_rec_flt["handled"])
                    self.assertIn("withdrawn note", r_rec_flt["reply"])
                    self.assertNotIn("other room secret", r_rec_flt["reply"])

                    # /open-loops and alias /loops
                    for cmd_text in ("/open-loops 7", "/loops"):
                        r_loops = handle_owner_command(
                            "owner@im.wechat",
                            cmd_text,
                            config=cfg,
                            guard=guard,
                            send_reply=False,
                        )
                        self.assertTrue(r_loops["handled"])
                        self.assertIn("Can you send the invoice?", r_loops["reply"])

                    # /find uses /api/index/search and falls back to /api/search when empty
                    r_find = handle_owner_command(
                        "owner@im.wechat",
                        "/find roadmap",
                        config=cfg,
                        guard=guard,
                        send_reply=False,
                    )
                    self.assertIn("[file] Budget.pdf: Semantic match for roadmap", r_find["reply"])

                    r_find_fb = handle_owner_command(
                        "owner@im.wechat",
                        "/find fallback_only",
                        config=cfg,
                        guard=guard,
                        send_reply=False,
                    )
                    self.assertIn("Match for fallback_only", r_find_fb["reply"])
                    self.assertIn("[REDACTED]", r_find_fb["reply"])

                    # /summary handles resolved, ambiguous, and missing
                    r_sum = handle_owner_command(
                        "owner@im.wechat",
                        "/summary Eng",
                        config=cfg,
                        guard=guard,
                        send_reply=False,
                    )
                    self.assertIn("Summary: Eng Team", r_sum["reply"])
                    self.assertIn("Ship v0.6.0 today", r_sum["reply"])

                    r_ambig = handle_owner_command(
                        "owner@im.wechat",
                        "/summary ambig",
                        config=cfg,
                        guard=guard,
                        send_reply=False,
                    )
                    self.assertIn("Multiple matching chats", r_ambig["reply"])
                    self.assertIn("Design Group A", r_ambig["reply"])

                    r_missing = handle_owner_command(
                        "owner@im.wechat",
                        "/summary missing",
                        config=cfg,
                        guard=guard,
                        send_reply=False,
                    )
                    self.assertIn("no matching session found", r_missing["reply"])

                    # Unknown unallowlisted sender still cannot invoke new commands
                    for blocked_cmd in ("/unread", "/open-loops", "/summary Eng", "/find test"):
                        r_blk = handle_owner_command(
                            "unapproved@im.wechat",
                            blocked_cmd,
                            config=cfg,
                            guard=guard,
                            send_reply=False,
                        )
                        self.assertFalse(r_blk["handled"])
                        self.assertFalse(r_blk["authorized"])
                finally:
                    guard.close()

            # _format_dossier_reply supports both wechat-mcp real schema and legacy keys
            from ilink import _format_dossier_reply

            real_payload = {
                "found": True,
                "window_days": 30,
                "contact": {
                    "username": "contact_real_01",
                    "nick_name": "RealBob",
                    "display_name": "BobDisplay",
                },
                "relationship": {"dm_count": 9},
                "shared_groups": [{"username": "room1"}, {"username": "room2"}],
                "direct_messages": [
                    {"time": "12:00", "sender_name": "RealBob", "content": "check deck"}
                ],
                "open_loops": {
                    "unanswered_questions": [{"text": "When is demo?"}],
                    "commitments": [{"text": "I will send slides"}],
                },
            }
            formatted = _format_dossier_reply("Bob", real_payload)
            self.assertIn("Dossier: RealBob (contact_real_01)", formatted)
            self.assertIn("Shared groups: 2", formatted)
            self.assertIn("Open loops (2):", formatted)
            self.assertIn("When is demo?", formatted)

            formatted_zh = _format_dossier_reply("Bob", real_payload, lang="zh")
            self.assertIn("联系人档案：RealBob (contact_real_01)", formatted_zh)
            self.assertIn("共同群：2 个", formatted_zh)
            self.assertIn("待跟进事项（2）：", formatted_zh)
        finally:
            mock_mcp.close()

    def test_chinese_owner_commands_and_ilink_lang_zh(self) -> None:
        cfg_zh = ILinkConfig.from_env({"ILINK_LANG": "zh-CN"})
        self.assertEqual(cfg_zh.lang, "zh")
        cfg_en = ILinkConfig.from_env({})
        self.assertEqual(cfg_en.lang, "en")

        with tempfile.TemporaryDirectory() as td:
            guard = SendGuard(
                GuardConfig(
                    state_file=os.path.join(td, "guard.sqlite"),
                    allowed_targets=("owner_zh@im.wechat",),
                    min_target_interval=0,
                    min_global_interval=0,
                )
            )
            try:
                # English /help with ILINK_LANG=zh returns Chinese help
                r_zh = handle_owner_command(
                    "owner_zh@im.wechat",
                    "/help",
                    config=cfg_zh,
                    guard=guard,
                    send_reply=False,
                )
                self.assertTrue(r_zh["handled"])
                self.assertIn("微信本地只读助手", r_zh["reply"])
                self.assertIn("/未读", r_zh["reply"])

                # Chinese alias /帮助 auto-replies in Chinese even under default en config
                r_alias = handle_owner_command(
                    "owner_zh@im.wechat",
                    "/帮助",
                    config=cfg_en,
                    guard=guard,
                    send_reply=False,
                )
                self.assertTrue(r_alias["handled"])
                self.assertEqual(r_alias["command"], "/help")
                self.assertIn("微信本地只读助手", r_alias["reply"])
            finally:
                guard.close()


if __name__ == "__main__":
    unittest.main()
