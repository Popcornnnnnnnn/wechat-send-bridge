# Safety and risk

This repo is deliberately the **boring** half of the problem. Read this before you
point it at an account you care about.

## What this repo does to the account

`wxsend` posts synthetic keyboard/mouse events to the *official, signed* WeChat
app. From Tencent's side, the traffic is a normal desktop-client connection —
because it is one. There is no custom protocol, no injected module, no patched
binary, no altered signature.

The realistic risk is therefore **behavioural**, not technical:

- unsolicited bulk messaging, spammy reply rates, or replying to strangers
- running it while the account is also being used by a human (focus fights)
- rapid-fire sends in a short window

Mitigations baked into this repo: empty rules by default, group messages off,
3s per-sender rate limit, 500-char cap, no self-echo, and `wxsend` aborts when the
window is small or not frontmost.

## Risk tiers — be honest about these

| Approach | Touches the client | Relative account risk |
| --- | --- | --- |
| Read-only local DB reader (wechat-mcp) | no | lowest |
| Synthetic UI events (`wxsend`, this repo) | no, external | low |
| Official APIs (WeCom / webhook to yourself) | no | none (compliant) |
| In-process hook / Frida (upstream `wechat_chatter`) | yes | medium-high |
| Simulated protocol client (iPad/Web reverse) | no, but fake client | highest |

Do **not** claim "100% safe" or "绝对不封号" anywhere, in the README or in forum
replies. Absolutes are both wrong and instantly discrediting.

## Rules of thumb

1. Smoke-test against **File Transfer / 文件传输助手** first, always.
2. Keep a per-target allowlist; never run `default_reply` against strangers.
3. Space real sends minutes apart during bring-up.
4. Keep the account you experiment with separate from your main one.
5. If a send fails twice, stop and inspect — do not let an agent retry-loop.

## What was intentionally left out

The private send stack that drives WeChat's internal send function by binary
offset is **not** published here, and its offsets are not included. Reasons:

- redistributing offsets derived from Tencent's binary is legally exposed
- it hard-binds to one exact WeChat build and breaks on every update
- it invites exactly the high-frequency automation that gets accounts limited

If you still want that route, use the upstream GPL project
[wechat_chatter](https://github.com/yincongcyincong/wechat_chatter) directly, on a
test account, and keep it out of this repo's dependency graph.
See [docs/DESIGN.md](docs/DESIGN.md) for the full reasoning and for how to send
improvements back upstream without pulling GPL code into this repo.
