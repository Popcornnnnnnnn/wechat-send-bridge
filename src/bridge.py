#!/usr/bin/env python3
"""Local auto-reply bridge + dashboard.

Transport-agnostic: it speaks the OneBot HTTP shape, so it works with any
sender you run yourself (including third-party ones) and stays independent
of how messages actually reach WeChat.

- Receives forwarded events on POST /onebot          (BRIDGE_LISTEN)
- Sends via the configured send API                  (ONEBOT_SEND_API)
- Serves a live dashboard at GET / and GET /events
- Manual test send via POST /send

Safe by default:
  * rules are empty until you add them
  * group messages ignored unless allow_groups is true
  * self messages never echoed unless ENABLE_SELF_ECHO=1
  * per-sender rate limit (MIN_INTERVAL, default 3s)
  * reply length cap (MAX_REPLY_LEN, default 500)

Environment:
  SELF_WXID        your own wxid (used to detect self messages)
  ONEBOT_TOKEN     bearer token for the send API
  ONEBOT_SEND_API  send endpoint (default http://127.0.0.1:58080/send_private_msg)
  BRIDGE_LISTEN    listen address (default 127.0.0.1:36060)
  BRIDGE_RULES     rules file path
"""
import collections
import html
import http.server
import json
import os
import time
import urllib.request

TOKEN = os.environ.get("ONEBOT_TOKEN", "")
SEND_API = os.environ.get("ONEBOT_SEND_API", "http://127.0.0.1:58080/send_private_msg")
SELF_WXID = os.environ.get("SELF_WXID", "")
LISTEN = os.environ.get("BRIDGE_LISTEN", "127.0.0.1:36060")
LOG = os.environ.get("BRIDGE_LOG", "/tmp/autoreply.log")
RULES_FILE = os.environ.get("BRIDGE_RULES", os.path.join(os.path.dirname(os.path.abspath(__file__)), "autoreply-rules.json"))
REPLY_PREFIX = os.environ.get("REPLY_PREFIX", "auto:")
MIN_INTERVAL = float(os.environ.get("MIN_INTERVAL", "3"))
ENABLE_SELF_ECHO = os.environ.get("ENABLE_SELF_ECHO", "0") == "1"
MAX_REPLY_LEN = int(os.environ.get("MAX_REPLY_LEN", "500"))

EVENTS = collections.deque(maxlen=300)
_last_reply = {}


def now():
    return time.strftime("%H:%M:%S")


def log(msg):
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + str(msg)
    print(line, flush=True)
    try:
        with open(LOG, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass


def add_event(direction, target, text, result=""):
    EVENTS.append({"t": now(), "dir": direction, "target": target, "text": text, "result": result})


def load_rules():
    try:
        with open(RULES_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def send_text(target, text):
    body = json.dumps({"user_id": target, "message": [{"type": "text", "data": {"text": text}}]}).encode()
    req = urllib.request.Request(SEND_API, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    if TOKEN:
        req.add_header("Authorization", "Bearer " + TOKEN)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.read().decode(errors="replace")
    except Exception as e:
        return "ERR " + repr(e)


def extract_text(ev):
    parts = []
    for m in ev.get("message") or []:
        if m.get("type") == "text":
            parts.append(((m.get("data") or {}).get("text") or ""))
        elif m.get("type") == "image":
            parts.append("[image]")
    return "".join(parts)


DASH = """<!doctype html><html><head><meta charset="utf-8"><title>WeChat auto-reply</title>
<style>
body{font:13px -apple-system,system-ui,sans-serif;margin:16px;background:#111;color:#ddd}
h2{margin:0 0 10px;font-size:15px}
table{border-collapse:collapse;width:100%}
td,th{padding:4px 8px;border-bottom:1px solid #2a2a2a;text-align:left;vertical-align:top}
th{color:#888;font-weight:500}
.in{color:#7ad} .out{color:#9e9} .err{color:#f77}
input,button{font:13px inherit;padding:5px 8px;border-radius:6px;border:1px solid #333;background:#1b1b1b;color:#ddd}
button{cursor:pointer} .bar{display:flex;gap:8px;margin:12px 0}
.mono{font-family:ui-monospace,Menlo,monospace}
</style></head><body>
<h2>WeChat auto-reply monitor</h2>
<div class="bar"><span class="in">in</span> received &nbsp; <span class="out">out</span> auto-sent &nbsp; <span class="err">err</span> failed</div>
<div class="bar">
  <input id="t" placeholder="target wxid / filehelper" style="width:260px">
  <input id="m" placeholder="test message" style="width:300px">
  <button onclick="sendTest()">Send test</button>
  <span id="st" class="mono" style="color:#888"></span>
</div>
<table><thead><tr><th>time</th><th>dir</th><th>to/from</th><th>text</th><th>result</th></tr></thead><tbody id="b"></tbody></table>
<script>
async function refresh(){
  try{const r=await fetch('/events');const a=await r.json();
    document.getElementById('b').innerHTML=a.map(e=>`<tr><td class="mono">${e.t}</td><td class="${e.dir}">${e.dir}</td><td class="mono">${e.target||''}</td><td>${e.text||''}</td><td class="mono">${e.result||''}</td></tr>`).join('');
  }catch(e){}
}
async function sendTest(){
  const t=document.getElementById('t').value.trim(), m=document.getElementById('m').value.trim();
  if(!t||!m) return;
  const r=await fetch('/send',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({target:t,text:m})});
  document.getElementById('st').textContent=await r.text(); refresh();
}
setInterval(refresh,1500); refresh();
</script></body></html>"""


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if self.path.startswith("/events"):
            self._json(list(EVENTS))
            return
        b = DASH.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n)
        if self.path.startswith("/send"):
            try:
                req = json.loads(raw)
                t = (req.get("target") or "").strip()
                m = (req.get("text") or "").strip()
            except Exception:
                self._json({"status": "bad json"}, 400)
                return
            if not t or not m:
                self._json({"status": "target and text required"}, 400)
                return
            res = send_text(t, m)
            add_event("out", t, m, "manual " + res)
            log("manual send -> %s %r => %s" % (t, m, res))
            self._json({"status": "ok", "result": res})
            return
        try:
            ev = json.loads(raw)
        except Exception as e:
            log("bad json: %r" % e)
            self._json({"status": "bad json"}, 400)
            return
        try:
            self.handle_event(ev)
        except Exception as e:
            log("handler error: %r" % e)
        self._json({"status": "ok"})

    def handle_event(self, ev):
        post_type = ev.get("post_type")
        msg_type = ev.get("message_type")
        user = ev.get("user_id") or ""
        group = ev.get("group_id") or ""
        selfid = ev.get("self_id") or ""
        sender = (ev.get("sender") or {}).get("nickname") or ""
        text = extract_text(ev)
        add_event("in", user or group, text, "sender=%r" % sender)
        log("event post=%s mtype=%s user=%s self=%s group=%s sender=%r text=%r" % (
            post_type, msg_type, user, selfid, group, sender, text))
        if post_type != "message" or not text:
            return
        if text.lstrip().startswith("<") or text == "[image]":
            log("skip: non-plain/xml payload")
            return
        if user and user == selfid:
            log("skip: self message")
            return
        if text.startswith(REPLY_PREFIX):
            log("skip: reply-prefixed text")
            return
        nowt = time.time()
        if nowt - _last_reply.get(user, 0) < MIN_INTERVAL:
            log("rate-limited %s" % user)
            return

        rules = load_rules()
        if group and not rules.get("allow_groups"):
            log("skip: group message (allow_groups=false)")
            return
        for r in rules.get("rules") or []:
            senders = r.get("senders") or []
            if senders and user not in senders and sender not in senders:
                continue
            contains = r.get("contains") or ""
            if contains and contains not in text:
                continue
            reply = (r.get("reply") or "").replace("{text}", text[:MAX_REPLY_LEN])[:MAX_REPLY_LEN]
            target = r.get("target") or user
            if not reply or not target:
                continue
            _last_reply[user] = nowt
            res = send_text(target, reply)
            add_event("out", target, reply, "rule " + res)
            log("rule reply -> %s %r => %s" % (target, reply, res))
            return

        if user == SELF_WXID or user == "filehelper":
            if not (ENABLE_SELF_ECHO or rules.get("enable_self_echo")):
                log("skip: self echo disabled")
                return
            _last_reply[user] = nowt
            reply = ("auto: " + text)[:MAX_REPLY_LEN]
            res = send_text("filehelper", reply)
            add_event("out", "filehelper", reply, "self " + res)
            log("self echo -> filehelper %r => %s" % (reply, res))
        else:
            default_reply = (rules.get("default_reply") or "").strip()
            if default_reply:
                _last_reply[user] = nowt
                reply = default_reply.replace("{text}", text[:MAX_REPLY_LEN])[:MAX_REPLY_LEN]
                res = send_text(user, reply)
                add_event("out", user, reply, "default " + res)
                log("default reply -> %s %r => %s" % (user, reply, res))
            else:
                log("no rule for user %s; ignored (safe default)" % user)


def main():
    host, port = LISTEN.split(":")
    srv = http.server.ThreadingHTTPServer((host, int(port)), Handler)
    log("bridge+dashboard on http://%s:%s/" % (host, port))
    srv.serve_forever()


if __name__ == "__main__":
    main()
