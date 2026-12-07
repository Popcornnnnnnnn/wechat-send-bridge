"""Synthetic-inbound loop test: drive rules -> ledger -> wxsend -> File Transfer.

Run with PYTHONPATH=src from the wechat-mcp repo, using its venv python.
"""
from __future__ import annotations

import json
import os
import tempfile

from wechat_mcp.reply import (
    CommandTransport,
    IncomingMessage,
    OutboundLedger,
    ReplyEngine,
    ReplyRule,
    RuleSet,
)

HERE = os.path.dirname(os.path.abspath(__file__))
WXSEND = os.environ.get("WXSEND", os.path.join(HERE, "..", "wxsend"))
KEY = "reply:filehelper:999001"


def main() -> int:
    ledger_path = os.path.join(tempfile.gettempdir(), "wxreply-synthetic.sqlite")
    try:
        os.remove(ledger_path)
    except FileNotFoundError:
        pass
    ledger = OutboundLedger(ledger_path)
    ruleset = RuleSet(
        [
            ReplyRule(
                name="synthetic",
                body="auto-reply smoke: {body}",
                session="filehelper",
                target_name="File Transfer",
                match="any",
                enabled=True,
                priority=100,
            )
        ]
    )
    transport = CommandTransport([WXSEND, "json"], timeout=25)
    engine = ReplyEngine(
        ledger,
        ruleset,
        self_wxid="me",
        transport=transport,
        resolve_display_name=lambda s: "File Transfer",
    )
    msg = IncomingMessage(
        session="filehelper",
        msg_id=999001,
        sender_wxid="tester",
        sender_name="Tester",
        text="hello",
        msg_type=1,
    )
    print("ingest:", json.dumps(engine.ingest([msg])))
    print("flush:", json.dumps(engine.flush()))
    print("counts:", json.dumps(ledger.counts()))
    rec = ledger.get(KEY)
    if rec:
        print(
            "record:",
            json.dumps({k: rec[k] for k in ("idempotency_key", "target", "body", "state", "attempts", "last_error")}),
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
