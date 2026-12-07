#!/usr/bin/env python3
"""Local auto-reply bridge + SendGuard + dashboard.

Transport-agnostic: speaks the OneBot HTTP event shape and supports sending
either via an OneBot HTTP endpoint (BRIDGE_TRANSPORT=onebot) or via the
injection-free wxsend binary (BRIDGE_TRANSPORT=wxsend).

Endpoints:
  GET  /            Live dashboard (status, quotas, approvals, events)
  GET  /events      Recent event log (JSON list)
  GET  /status      SendGuard state, counts, limits, and config summary
  GET  /approvals   Pending (or ?status=all) manual approvals
  POST /onebot      Receive forwarded events -> humanized delay queue -> SendGuard
  POST /send        Manual send protected by SendGuard
  POST /control     Pause or resume SendGuard {"paused": bool, "reason": str}
  POST /approve     Approve and deliver a pending approval {"id": str}
  POST /reject      Reject a pending approval {"id": str}
"""
from __future__ import annotations

import collections
import http.server
import inspect
import json
import math
import os
import queue
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Optional

from guard import GuardConfig, GuardDecision, SendGuard

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(_HERE)

TOKEN = os.environ.get("ONEBOT_TOKEN", "")
SEND_API = os.environ.get("ONEBOT_SEND_API", "http://127.0.0.1:58080/send_private_msg")
SELF_WXID = os.environ.get("SELF_WXID", "")
LISTEN = os.environ.get("BRIDGE_LISTEN", "127.0.0.1:36060")
LOG = os.environ.get("BRIDGE_LOG", "/tmp/autoreply.log")
RULES_FILE = os.environ.get(
    "BRIDGE_RULES", os.path.join(_HERE, "autoreply-rules.json")
)
REPLY_PREFIX = os.environ.get("REPLY_PREFIX", "auto:")
ENABLE_SELF_ECHO = os.environ.get("ENABLE_SELF_ECHO", "0") == "1"
BRIDGE_TRANSPORT = os.environ.get("BRIDGE_TRANSPORT", "onebot").strip().lower() or "onebot"
WXSEND_BIN = os.environ.get("WXSEND_BIN", os.path.join(_REPO_ROOT, "wxsend"))
MAX_REQUEST_BYTES = 1_048_576


def now() -> str:
    return time.strftime("%H:%M:%S")


def default_log(msg: str) -> None:
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + str(msg)
    print(line, flush=True)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def load_rules(path: Optional[str] = None) -> dict[str, Any]:
    target_path = path or os.environ.get("BRIDGE_RULES", RULES_FILE)
    try:
        with open(target_path, encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def extract_text(ev: dict[str, Any]) -> str:
    parts: list[str] = []
    messages = ev.get("message")
    if not isinstance(messages, list):
        return ""
    for m in messages:
        if not isinstance(m, dict):
            continue
        if m.get("type") == "text":
            data = m.get("data")
            text_val = data.get("text") if isinstance(data, dict) else ""
            parts.append(str(text_val or ""))
        elif m.get("type") == "image":
            parts.append("[image]")
    return "".join(parts)


class OneBotTransport:
    """Send text via OneBot HTTP POST endpoint."""

    def __init__(
        self,
        send_api: Optional[str] = None,
        token: Optional[str] = None,
        timeout: float = 15.0,
    ) -> None:
        self.send_api = send_api if send_api is not None else os.environ.get("ONEBOT_SEND_API", SEND_API)
        self.token = token if token is not None else os.environ.get("ONEBOT_TOKEN", TOKEN)
        self.timeout = timeout

    def __call__(
        self, target: str, text: str, display_name: str = ""
    ) -> tuple[bool, str]:
        del display_name
        body = json.dumps(
            {"user_id": target, "message": [{"type": "text", "data": {"text": text}}]}
        ).encode("utf-8")
        req = urllib.request.Request(self.send_api, data=body, method="POST")
        req.add_header("Content-Type", "application/json")
        if self.token:
            req.add_header("Authorization", "Bearer " + self.token)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                resp_text = r.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            try:
                return False, "ERR " + repr(e)
            finally:
                e.close()
        except Exception as e:
            return False, "ERR " + repr(e)

        try:
            parsed = json.loads(resp_text)
        except Exception:
            parsed = None
        if isinstance(parsed, dict):
            if parsed.get("status") == "failed":
                return False, resp_text
            retcode = parsed.get("retcode")
            if isinstance(retcode, int) and retcode != 0:
                return False, resp_text
        return True, resp_text


class WxSendTransport:
    """Send text via the injection-free wxsend CLI (`wxsend json`)."""

    def __init__(
        self, bin_path: Optional[str] = None, timeout: float = 30.0
    ) -> None:
        self.bin_path = (
            bin_path if bin_path is not None else os.environ.get("WXSEND_BIN", WXSEND_BIN)
        )
        self.timeout = timeout

    def __call__(
        self, target: str, text: str, display_name: str = ""
    ) -> tuple[bool, str]:
        payload = json.dumps(
            {
                "target": target,
                "display_name": display_name or target,
                "body": text,
            }
        ).encode("utf-8")
        try:
            proc = subprocess.run(
                [self.bin_path, "json"],
                input=payload,
                capture_output=True,
                timeout=self.timeout,
            )
        except Exception as e:
            return False, "ERR " + repr(e)

        stdout_text = proc.stdout.decode("utf-8", errors="replace").strip()
        stderr_text = proc.stderr.decode("utf-8", errors="replace").strip()

        parsed: Optional[dict[str, Any]] = None
        if stdout_text:
            for line in reversed(stdout_text.splitlines()):
                candidate = line.strip()
                if not candidate:
                    continue
                try:
                    obj = json.loads(candidate)
                except Exception:
                    continue
                if isinstance(obj, dict):
                    parsed = obj
                    break

        if proc.returncode == 0 and parsed is not None and parsed.get("state") == "sent":
            return True, stdout_text

        if parsed is not None and parsed.get("detail"):
            return False, str(parsed["detail"])
        detail = stderr_text or stdout_text or f"wxsend exit {proc.returncode}"
        return False, detail


def build_transport(
    transport_name: Optional[str] = None,
) -> Callable[[str, str, str], tuple[bool, str]]:
    name = (
        transport_name
        if transport_name is not None
        else os.environ.get("BRIDGE_TRANSPORT", BRIDGE_TRANSPORT)
    ).strip().lower() or "onebot"
    if name == "onebot":
        return OneBotTransport()
    if name == "wxsend":
        return WxSendTransport()
    raise ValueError(f"unsupported BRIDGE_TRANSPORT: {name!r}")


def send_text(target: str, text: str, display_name: str = "") -> str:
    """Module-level helper returning transport output string."""
    ok, detail = build_transport()(target, text, display_name)
    return detail if ok or detail.startswith("ERR ") else "ERR " + detail


def _invoke_sender(
    sender: Callable[..., Any], target: str, text: str, display_name: str
) -> tuple[bool, str]:
    try:
        sig = inspect.signature(sender)
        params = list(sig.parameters.values())
        accepts_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
        positional = [
            p
            for p in params
            if p.kind
            in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        if accepts_varargs or len(positional) >= 3 or "display_name" in sig.parameters:
            res = sender(target, text, display_name)
        else:
            res = sender(target, text)
    except (ValueError, TypeError):
        res = sender(target, text, display_name)

    if isinstance(res, tuple) and len(res) == 2:
        return bool(res[0]), str(res[1])
    if isinstance(res, dict):
        ok = res.get("state") == "sent" or res.get("ok") is True
        return ok, json.dumps(res)
    if isinstance(res, str):
        return (not res.startswith("ERR ")), res
    return bool(res), str(res)


def _decision_http_status(decision: GuardDecision) -> int:
    if decision.action == "require_approval":
        return 202
    if decision.code in (
        "rate_limited",
        "quota_exceeded",
        "duplicate_same_target",
        "broadcast_suppressed",
    ):
        return 429
    if decision.code == "invalid_target":
        return 400
    return 403


@dataclass
class _QueuedReply:
    target: str
    reply: str
    display_name: str
    is_group: bool
    tag: str
    delay: float


class BridgeApp:
    """Stateful coordinator for HTTP routes, SendGuard, and humanized auto-replies."""

    def __init__(
        self,
        *,
        guard: Optional[SendGuard] = None,
        sender: Optional[Callable[..., Any]] = None,
        rules_loader: Optional[Callable[[], dict[str, Any]]] = None,
        self_wxid: Optional[str] = None,
        reply_prefix: Optional[str] = None,
        enable_self_echo: Optional[bool] = None,
        log_fn: Optional[Callable[[str], None]] = None,
        start_worker: bool = True,
    ) -> None:
        self._owns_guard = guard is None
        self.guard = guard if guard is not None else SendGuard(GuardConfig.from_env())
        self.sender = sender if sender is not None else build_transport()
        self.rules_loader = rules_loader if rules_loader is not None else load_rules
        self.self_wxid = (
            self_wxid if self_wxid is not None else os.environ.get("SELF_WXID", SELF_WXID)
        )
        self.reply_prefix = (
            reply_prefix
            if reply_prefix is not None
            else os.environ.get("REPLY_PREFIX", REPLY_PREFIX)
        )
        if enable_self_echo is not None:
            self.enable_self_echo = enable_self_echo
        else:
            self.enable_self_echo = os.environ.get("ENABLE_SELF_ECHO", "0") == "1"
        self.log = log_fn if log_fn is not None else default_log

        self.events: collections.deque[dict[str, Any]] = collections.deque(maxlen=300)
        self._events_lock = threading.Lock()
        self._queue: queue.Queue[Optional[_QueuedReply]] = queue.Queue()
        self._stop_event = threading.Event()
        self._worker_cond = threading.Condition()
        self._pending_tasks = 0
        self._worker: Optional[threading.Thread] = None

        if start_worker:
            self._worker = threading.Thread(
                target=self._worker_loop, name="bridge-reply-worker", daemon=True
            )
            self._worker.start()

    def add_event(self, direction: str, target: str, text: str, result: str = "") -> None:
        with self._events_lock:
            self.events.append(
                {
                    "t": now(),
                    "dir": direction,
                    "target": target,
                    "text": text,
                    "result": result,
                }
            )

    def get_events(self) -> list[dict[str, Any]]:
        with self._events_lock:
            return list(self.events)

    def send_via_transport(
        self, target: str, text: str, display_name: str = ""
    ) -> tuple[bool, str]:
        try:
            return _invoke_sender(self.sender, target, text, display_name)
        except Exception as e:
            return False, "ERR " + repr(e)

    def _enqueue_reply(
        self,
        *,
        target: str,
        reply: str,
        display_name: str,
        is_group: bool,
        tag: str,
    ) -> float:
        delay = self.guard.compute_human_delay(reply)
        item = _QueuedReply(
            target=target,
            reply=reply,
            display_name=display_name,
            is_group=is_group,
            tag=tag,
            delay=delay,
        )
        with self._worker_cond:
            self._pending_tasks += 1
        self._queue.put(item)
        return delay

    def wait_idle(self, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        with self._worker_cond:
            while self._pending_tasks > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._worker_cond.wait(remaining)
            return True

    def shutdown(self, timeout: float = 2.0) -> None:
        self._stop_event.set()
        self._queue.put(None)
        if self._worker is not None and self._worker.is_alive():
            self._worker.join(timeout=timeout)
        if self._owns_guard:
            self.guard.close()

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            item = self._queue.get()
            if item is None:
                self._queue.task_done()
                break
            try:
                self._process_queued_reply(item)
            except Exception as e:
                self.log("worker error: %r" % e)
            finally:
                self._queue.task_done()
                with self._worker_cond:
                    self._pending_tasks = max(0, self._pending_tasks - 1)
                    if self._pending_tasks == 0:
                        self._worker_cond.notify_all()

    def _process_queued_reply(self, item: _QueuedReply) -> None:
        remaining = max(0.0, float(item.delay))
        while remaining > 0.0:
            if self._stop_event.is_set() or self.guard.is_paused():
                self.add_event("err", item.target, item.reply, f"{item.tag} aborted: paused")
                self.log(f"{item.tag} aborted during delay (paused/shutdown) -> {item.target}")
                return
            chunk = min(0.25, remaining)
            if self._stop_event.wait(chunk):
                return
            remaining -= chunk

        if self._stop_event.is_set() or self.guard.is_paused():
            self.add_event("err", item.target, item.reply, f"{item.tag} aborted: paused")
            self.log(f"{item.tag} aborted before reserve (paused) -> {item.target}")
            return

        decision = self.guard.check_and_reserve(
            item.target,
            item.reply,
            is_group=item.is_group,
            display_name=item.display_name,
            source="auto",
        )
        if decision.action == "require_approval":
            self.add_event(
                "out",
                item.target,
                item.reply,
                f"{item.tag} approval_required {decision.approval_id}",
            )
            self.log(
                f"{item.tag} queued for approval -> {item.target} id={decision.approval_id}"
            )
            return
        if not decision.allowed:
            self.add_event(
                "err",
                item.target,
                item.reply,
                f"{item.tag} blocked:{decision.code} {decision.reason}",
            )
            self.log(
                f"{item.tag} blocked -> {item.target} code={decision.code} reason={decision.reason}"
            )
            return

        ok, res = self.send_via_transport(
            item.target, item.reply, display_name=item.display_name
        )
        self.guard.record_outcome(decision.reservation_id, ok=ok, detail=res)
        if ok:
            self.add_event("out", item.target, item.reply, f"{item.tag} {res}")
            self.log(f"{item.tag} reply -> {item.target} {item.reply!r} => {res}")
        else:
            self.add_event("err", item.target, item.reply, f"{item.tag} failed {res}")
            self.log(f"{item.tag} reply FAILED -> {item.target} {item.reply!r} => {res}")

    def handle_manual_send(self, req: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        raw_target = req.get("target")
        raw_text = req.get("text") if "text" in req else req.get("body")
        if not isinstance(raw_target, str) or not isinstance(raw_text, str):
            return 400, {"status": "bad_request", "reason": "target and text must be strings"}
        raw_dn = req.get("display_name", "")
        if raw_dn is None:
            raw_dn = ""
        if not isinstance(raw_dn, str):
            return 400, {"status": "bad_request", "reason": "display_name must be a string"}
        if "is_group" in req and not isinstance(req["is_group"], bool):
            return 400, {"status": "bad_request", "reason": "is_group must be boolean"}

        t = raw_target.strip()
        m = raw_text.strip()
        display_name = raw_dn.strip()
        is_group = bool(req.get("is_group", False))

        if not t or not m:
            return 400, {"status": "target and text required"}

        decision = self.guard.check_and_reserve(
            t,
            m,
            is_group=is_group,
            display_name=display_name,
            source="manual",
        )
        if decision.action == "require_approval":
            self.add_event(
                "out", t, m, f"manual approval_required {decision.approval_id}"
            )
            self.log(f"manual send queued for approval -> {t} id={decision.approval_id}")
            return 202, {
                "status": "approval_required",
                "code": decision.code,
                "reason": decision.reason,
                "approval_id": decision.approval_id,
            }
        if not decision.allowed:
            code = _decision_http_status(decision)
            self.add_event("err", t, m, f"manual denied:{decision.code} {decision.reason}")
            self.log(f"manual send denied -> {t} code={decision.code} reason={decision.reason}")
            return code, {
                "status": "denied",
                "code": decision.code,
                "reason": decision.reason,
                "retry_after": decision.retry_after,
            }

        ok, res = self.send_via_transport(t, m, display_name=display_name)
        self.guard.record_outcome(decision.reservation_id, ok=ok, detail=res)
        if ok:
            self.add_event("out", t, m, "manual " + res)
            self.log("manual send -> %s %r => %s" % (t, m, res))
            return 200, {
                "status": "ok",
                "result": res,
                "reservation_id": decision.reservation_id,
            }

        self.add_event("err", t, m, "manual failed " + res)
        self.log("manual send FAILED -> %s %r => %s" % (t, m, res))
        return 502, {
            "status": "failed",
            "result": res,
            "reservation_id": decision.reservation_id,
            "guard_status": self.guard.status(),
        }

    def handle_control(self, req: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        paused = req.get("paused")
        if not isinstance(paused, bool):
            return 400, {"status": "bad_request", "reason": "boolean 'paused' required"}
        reason = str(req.get("reason") or "")
        st = self.guard.set_paused(paused, reason)
        self.add_event("ctl", "guard", "paused" if paused else "resumed", reason)
        self.log(f"guard control paused={paused} reason={reason!r}")
        return 200, {"status": "ok", **st}

    def handle_approve(self, req: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        raw_id = req.get("id") if "id" in req else req.get("approval_id")
        approval_id = raw_id.strip() if isinstance(raw_id, str) else ""
        if not approval_id:
            return 400, {"status": "bad_request", "reason": "approval id required"}

        claim_status, appr = self.guard.claim_approval(approval_id)
        if claim_status == "not_found" or appr is None:
            return 404, {"status": "not_found", "reason": "approval not found"}
        if claim_status != "claimed":
            return 409, {
                "status": "conflict",
                "reason": f"approval already {appr['status']}",
                "approval": appr,
            }

        try:
            decision = self.guard.check_and_reserve(
                appr["target"],
                appr["body"],
                is_group=appr["target"].endswith("@chatroom"),
                display_name=appr.get("display_name") or "",
                source="approval",
                bypass_approval=True,
            )
            if not decision.allowed:
                restored = self.guard.release_approval(approval_id) or appr
                code = _decision_http_status(decision)
                return code, {
                    "status": "denied",
                    "code": decision.code,
                    "reason": decision.reason,
                    "retry_after": decision.retry_after,
                    "approval": restored,
                }

            ok, res = self.send_via_transport(
                appr["target"],
                appr["body"],
                display_name=appr.get("display_name") or "",
            )
            self.guard.record_outcome(decision.reservation_id, ok=ok, detail=res)
            if ok:
                updated = self.guard.resolve_approval(approval_id, True)
                self.add_event("out", appr["target"], appr["body"], "approved " + res)
                self.log(f"approval delivered -> {appr['target']} id={approval_id}")
                return 200, {
                    "status": "ok",
                    "result": res,
                    "approval": updated,
                }

            restored = self.guard.release_approval(approval_id)
            self.add_event(
                "err", appr["target"], appr["body"], f"approval send failed {res}"
            )
            self.log(f"approval send FAILED -> {appr['target']} id={approval_id} => {res}")
            return 502, {
                "status": "failed",
                "result": res,
                "approval": restored,
                "guard_status": self.guard.status(),
            }
        except Exception:
            self.guard.release_approval(approval_id)
            raise

    def handle_reject(self, req: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        raw_id = req.get("id") if "id" in req else req.get("approval_id")
        approval_id = raw_id.strip() if isinstance(raw_id, str) else ""
        if not approval_id:
            return 400, {"status": "bad_request", "reason": "approval id required"}
        note = str(req.get("note") or "")

        appr = self.guard.get_approval(approval_id)
        if appr is None:
            return 404, {"status": "not_found", "reason": "approval not found"}
        if appr["status"] != "pending":
            return 409, {
                "status": "conflict",
                "reason": f"approval already {appr['status']}",
                "approval": appr,
            }
        updated = self.guard.resolve_approval(approval_id, False, note=note)
        if updated is None:
            return 404, {"status": "not_found", "reason": "approval not found"}
        if updated["status"] != "rejected":
            return 409, {
                "status": "conflict",
                "reason": f"approval already {updated['status']}",
                "approval": updated,
            }
        self.add_event("ctl", appr["target"], appr["body"], "rejected")
        self.log(f"approval rejected -> {appr['target']} id={approval_id}")
        return 200, {"status": "ok", "approval": updated}

    def handle_event(self, ev: dict[str, Any]) -> dict[str, Any]:
        post_type = ev.get("post_type")
        msg_type = ev.get("message_type")
        user = str(ev.get("user_id") or "")
        group = str(ev.get("group_id") or "")
        selfid = str(ev.get("self_id") or "")
        sender_obj = ev.get("sender")
        sender_name = (
            str(sender_obj.get("nickname") or "") if isinstance(sender_obj, dict) else ""
        )
        text = extract_text(ev)

        self.add_event("in", user or group, text, "sender=%r" % sender_name)
        self.log(
            "event post=%s mtype=%s user=%s self=%s group=%s sender=%r text=%r"
            % (post_type, msg_type, user, selfid, group, sender_name, text)
        )

        if post_type != "message" or not text:
            return {"queued": False, "reason": "not_message_or_empty"}
        if text.lstrip().startswith("<") or text == "[image]":
            self.log("skip: non-plain/xml payload")
            return {"queued": False, "reason": "non_plain_payload"}
        if user and user == selfid:
            self.log("skip: self message")
            return {"queued": False, "reason": "self_message"}
        if self.reply_prefix and text.startswith(self.reply_prefix):
            self.log("skip: reply-prefixed text")
            return {"queued": False, "reason": "reply_prefix"}

        rules = self.rules_loader() or {}
        if not isinstance(rules, dict):
            rules = {}
        is_group_event = bool(group) or msg_type == "group" or user.endswith("@chatroom")
        if is_group_event and not rules.get("allow_groups"):
            self.log("skip: group message (allow_groups=false)")
            return {"queued": False, "reason": "group_disabled"}

        max_len = self.guard.config.max_body_len

        rule_list = rules.get("rules")
        if isinstance(rule_list, list):
            for r in rule_list:
                if not isinstance(r, dict):
                    continue
                senders = r.get("senders") or []
                if isinstance(senders, (list, tuple, set)) and senders:
                    if user not in senders and sender_name not in senders:
                        continue
                contains = str(r.get("contains") or "")
                if contains and contains not in text:
                    continue
                reply_raw = str(r.get("reply") or "")
                chunk = text[:max_len] if max_len > 0 else text
                reply = reply_raw.replace("{text}", chunk)
                if max_len > 0:
                    reply = reply[:max_len]
                custom_target = str(r.get("target") or "").strip()
                target = custom_target or user
                if not reply or not target:
                    continue
                fallback_name = "" if (custom_target and custom_target != user) else sender_name
                display_name = str(r.get("target_name") or fallback_name or target).strip()
                delay = self._enqueue_reply(
                    target=target,
                    reply=reply,
                    display_name=display_name,
                    is_group=is_group_event or target.endswith("@chatroom"),
                    tag="rule",
                )
                return {"queued": True, "tag": "rule", "target": target, "delay": delay}

        if (self.self_wxid and user == self.self_wxid) or user == "filehelper":
            if not (self.enable_self_echo or rules.get("enable_self_echo")):
                self.log("skip: self echo disabled")
                return {"queued": False, "reason": "self_echo_disabled"}
            prefix = self.reply_prefix
            sep = "" if (not prefix or prefix.endswith(" ")) else " "
            reply = f"{prefix}{sep}{text}"
            if max_len > 0:
                reply = reply[:max_len]
            delay = self._enqueue_reply(
                target="filehelper",
                reply=reply,
                display_name="File Transfer",
                is_group=False,
                tag="self",
            )
            return {"queued": True, "tag": "self", "target": "filehelper", "delay": delay}

        default_reply = str(rules.get("default_reply") or "").strip()
        if default_reply and user:
            chunk = text[:max_len] if max_len > 0 else text
            reply = default_reply.replace("{text}", chunk)
            if max_len > 0:
                reply = reply[:max_len]
            delay = self._enqueue_reply(
                target=user,
                reply=reply,
                display_name=(sender_name or user).strip(),
                is_group=is_group_event or user.endswith("@chatroom"),
                tag="default",
            )
            return {"queued": True, "tag": "default", "target": user, "delay": delay}

        self.log("no rule for user %s; ignored (safe default)" % user)
        return {"queued": False, "reason": "no_matching_rule"}


DASH = """<!doctype html><html><head><meta charset="utf-8"><title>WeChat auto-reply</title>
<style>
body{font:13px -apple-system,system-ui,sans-serif;margin:16px;background:#111;color:#ddd}
h2{margin:0 0 10px;font-size:15px}
h3{margin:16px 0 8px;font-size:13px;color:#aaa}
table{border-collapse:collapse;width:100%}
td,th{padding:4px 8px;border-bottom:1px solid #2a2a2a;text-align:left;vertical-align:top}
th{color:#888;font-weight:500}
.in{color:#7ad} .out{color:#9e9} .err{color:#f77} .ctl{color:#db8}
input,button{font:13px inherit;padding:5px 8px;border-radius:6px;border:1px solid #333;background:#1b1b1b;color:#ddd}
button{cursor:pointer} .bar{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:10px 0}
.mono{font-family:ui-monospace,Menlo,monospace}
.pill{padding:3px 9px;border-radius:999px;font-size:12px;font-weight:600;border:1px solid #333}
.pill.ok{background:#132a18;color:#7ee089;border-color:#234e2c}
.pill.paused{background:#341616;color:#ff8a8a;border-color:#612424}
</style></head><body>
<h2>WeChat auto-reply monitor</h2>
<div class="bar">
  <span id="pill" class="pill ok">Loading...</span>
  <button id="toggleBtn" onclick="togglePause()">Pause</button>
  <span class="mono" style="color:#aaa">1m: <span id="q1m">-</span> &nbsp; 1h: <span id="q1h">-</span> &nbsp; 24h: <span id="q1d">-</span> &nbsp; failures: <span id="qfail">0</span></span>
</div>
<div class="bar"><span class="in">in</span> received &nbsp; <span class="out">out</span> auto-sent &nbsp; <span class="err">err</span> failed &nbsp; <span class="ctl">ctl</span> guard</div>
<div class="bar">
  <input id="t" placeholder="target id / filehelper" style="width:200px">
  <input id="dn" placeholder="display_name (optional, e.g. File Transfer)" style="width:240px">
  <input id="m" placeholder="test message" style="width:260px">
  <button onclick="sendTest()">Send test</button>
  <span id="st" class="mono" style="color:#888"></span>
</div>
<h3>Pending Approvals (<span id="apCount">0</span>)</h3>
<table><thead><tr><th>target</th><th>display</th><th>body</th><th>reason</th><th>action</th></tr></thead><tbody id="apBody"></tbody></table>
<h3>Events</h3>
<table><thead><tr><th>time</th><th>dir</th><th>to/from</th><th>text</th><th>result</th></tr></thead><tbody id="b"></tbody></table>
<script>
let guardPaused = false;
function esc(s){
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}
async function refresh(){
  try{
    const [er, sr, ar] = await Promise.all([
      fetch('/events'), fetch('/status'), fetch('/approvals')
    ]);
    const [events, status, approvals] = await Promise.all([
      er.json(), sr.json(), ar.json()
    ]);

    guardPaused = Boolean(status.paused);
    const pill = document.getElementById('pill');
    pill.className = 'pill ' + (guardPaused ? 'paused' : 'ok');
    pill.textContent = guardPaused
      ? ('PAUSED' + (status.paused_reason ? ': ' + status.paused_reason : ''))
      : 'Running';
    document.getElementById('toggleBtn').textContent = guardPaused ? 'Resume' : 'Pause';

    const c = status.counts || {};
    const lim = status.limits || {};
    document.getElementById('q1m').textContent = `${c.minute ?? 0}/${lim.max_per_minute ?? '-'}`;
    document.getElementById('q1h').textContent = `${c.hour ?? 0}/${lim.max_per_hour ?? '-'}`;
    document.getElementById('q1d').textContent = `${c.day ?? 0}/${lim.max_per_day ?? '-'}`;
    document.getElementById('qfail').textContent = String(status.consecutive_failures ?? 0);

    document.getElementById('apCount').textContent = String(approvals.length);
    document.getElementById('apBody').innerHTML = approvals.map(a =>
      `<tr><td class="mono">${esc(a.target)}</td><td>${esc(a.display_name||'')}</td><td>${esc(a.body)}</td><td class="mono">${esc(a.reason)}</td>` +
      `<td><button data-id="${esc(a.id)}" onclick="approveItem(this.dataset.id)">Approve</button> ` +
      `<button data-id="${esc(a.id)}" onclick="rejectItem(this.dataset.id)">Reject</button></td></tr>`
    ).join('');

    document.getElementById('b').innerHTML = events.map(e => {
      const dir = ['in','out','err','ctl'].includes(e.dir) ? e.dir : 'ctl';
      return `<tr><td class="mono">${esc(e.t)}</td><td class="${dir}">${esc(e.dir)}</td>` +
        `<td class="mono">${esc(e.target||'')}</td><td>${esc(e.text||'')}</td>` +
        `<td class="mono">${esc(e.result||'')}</td></tr>`;
    }).join('');
  }catch(e){}
}
async function togglePause(){
  const r = await fetch('/control', {
    method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify({paused: !guardPaused, reason: guardPaused ? '' : 'manual dashboard pause'})
  });
  document.getElementById('st').textContent = await r.text();
  refresh();
}
async function approveItem(id){
  const r = await fetch('/approve', {
    method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify({id})
  });
  document.getElementById('st').textContent = await r.text();
  refresh();
}
async function rejectItem(id){
  const r = await fetch('/reject', {
    method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify({id})
  });
  document.getElementById('st').textContent = await r.text();
  refresh();
}
async function sendTest(){
  const t = document.getElementById('t').value.trim();
  const dn = document.getElementById('dn').value.trim();
  const m = document.getElementById('m').value.trim();
  if(!t || !m) return;
  const payload = dn ? {target:t, display_name:dn, text:m} : {target:t, text:m};
  const r = await fetch('/send', {
    method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify(payload)
  });
  document.getElementById('st').textContent = await r.text();
  refresh();
}
setInterval(refresh, 1500);
refresh();
</script></body></html>"""


class Handler(http.server.BaseHTTPRequestHandler):
    app: Optional[BridgeApp] = None

    def log_message(self, *a: Any) -> None:
        pass

    def _app(self) -> BridgeApp:
        if self.app is not None:
            return self.app
        srv_app = getattr(self.server, "app", None)
        if srv_app is None:
            raise RuntimeError("BridgeApp not bound to server")
        return srv_app

    def _json(
        self,
        obj: Any,
        code: int = 200,
        headers: Optional[dict[str, str]] = None,
    ) -> None:
        b = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        if headers:
            for k, v in headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(b)

    def _check_csrf(self) -> Optional[str]:
        sec_fetch = self.headers.get("Sec-Fetch-Site")
        if sec_fetch is not None:
            if sec_fetch.strip().lower() not in ("same-origin", "none"):
                return f"cross-origin Sec-Fetch-Site blocked: {sec_fetch.strip()}"
        origin = self.headers.get("Origin")
        if origin is not None:
            origin_netloc = urllib.parse.urlparse(origin.strip()).netloc.lower()
            host_hdr = (self.headers.get("Host") or "").strip().lower()
            if not host_hdr and getattr(self.server, "server_address", None):
                srv_host, srv_port = self.server.server_address[:2]
                host_hdr = f"{srv_host}:{srv_port}".lower()
            if not origin_netloc or origin_netloc != host_hdr:
                return f"cross-origin Origin blocked: {origin.strip()}"
        return None

    def _read_json_body(self) -> tuple[int, dict[str, Any]]:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None or raw_len.strip() == "":
            n = 0
        else:
            try:
                n = int(raw_len.strip())
            except ValueError:
                return 400, {"status": "bad_request", "reason": "invalid Content-Length"}
        if n < 0:
            return 400, {"status": "bad_request", "reason": "invalid Content-Length"}
        if n > MAX_REQUEST_BYTES:
            return 413, {
                "status": "payload_too_large",
                "reason": f"request exceeds {MAX_REQUEST_BYTES} bytes",
            }
        raw = self.rfile.read(n)
        try:
            parsed = json.loads(raw)
        except Exception:
            return 400, {"status": "bad json"}
        if not isinstance(parsed, dict):
            return 400, {"status": "bad json"}
        return 0, parsed

    def do_GET(self) -> None:
        app = self._app()
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path

        if path == "/events":
            self._json(app.get_events())
            return
        if path == "/status":
            self._json(app.guard.status())
            return
        if path == "/approvals":
            qs = urllib.parse.parse_qs(parsed.query)
            status_param = (qs.get("status") or ["pending"])[0]
            status_filter = None if status_param == "all" else status_param
            self._json(app.guard.list_approvals(status=status_filter))
            return
        if path not in ("/", "/index.html"):
            self._json({"status": "not found"}, 404)
            return

        b = DASH.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_POST(self) -> None:
        app = self._app()
        csrf_err = self._check_csrf()
        if csrf_err is not None:
            self._json({"status": "forbidden", "reason": csrf_err}, 403)
            return

        path = urllib.parse.urlsplit(self.path).path
        err_code, req = self._read_json_body()
        if err_code:
            if err_code == 400 and path in ("/onebot", "/"):
                app.log("bad json on %s" % path)
            self._json(req, err_code)
            return

        if path == "/send":
            code, payload = app.handle_manual_send(req)
            hdrs = None
            if code == 429 and payload.get("retry_after"):
                hdrs = {"Retry-After": str(max(1, int(math.ceil(float(payload["retry_after"])))))}
            self._json(payload, code, headers=hdrs)
            return

        if path == "/control":
            code, payload = app.handle_control(req)
            self._json(payload, code)
            return

        if path == "/approve":
            code, payload = app.handle_approve(req)
            hdrs = None
            if code == 429 and payload.get("retry_after"):
                hdrs = {"Retry-After": str(max(1, int(math.ceil(float(payload["retry_after"])))))}
            self._json(payload, code, headers=hdrs)
            return

        if path == "/reject":
            code, payload = app.handle_reject(req)
            self._json(payload, code)
            return

        if path in ("/onebot", "/"):
            try:
                app.handle_event(req)
            except Exception as e:
                app.log("handler error: %r" % e)
            self._json({"status": "ok"})
            return

        self._json({"status": "not found"}, 404)


def make_handler(app: BridgeApp) -> type[Handler]:
    class BoundHandler(Handler):
        pass

    BoundHandler.app = app
    return BoundHandler


class _BridgeHTTPServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_server(
    host: str = "127.0.0.1",
    port: int = 0,
    app: Optional[BridgeApp] = None,
    **app_kwargs: Any,
) -> http.server.ThreadingHTTPServer:
    bound_app = app if app is not None else BridgeApp(**app_kwargs)
    srv = _BridgeHTTPServer((host, port), make_handler(bound_app))
    srv.app = bound_app  # type: ignore[attr-defined]
    return srv


def main() -> None:
    listen = os.environ.get("BRIDGE_LISTEN", LISTEN)
    host, port = listen.rsplit(":", 1)
    app = BridgeApp()
    srv = make_server(host, int(port), app=app)
    app.log("bridge+dashboard on http://%s:%s/ (transport=%s)" % (
        host,
        port,
        os.environ.get("BRIDGE_TRANSPORT", BRIDGE_TRANSPORT),
    ))
    try:
        srv.serve_forever()
    finally:
        srv.server_close()
        app.shutdown()


if __name__ == "__main__":
    main()
