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
- sending to the wrong chat if UI search fails to switch focus
- running it while the account is also being used by a human (focus fights)
- rapid-fire sends or identical broadcast messages in a short window
- macOS WeChat `4.2+` builds actively deterring desktop GUI automation / Computer Use by enabling `NSWindowSharingNone` (hiding the window from non-system captures) and stripping AX sidebar rows, and may force-logout sessions requiring QR re-login

## Multi-layer guardrails

Two independent layers enforce limits before a message ever leaves the client:

### 1. Native transport guardrails (`wxsend`)

- **Single-window Apple Vision OCR header check**: before pasting or clicking Send
  in `open` / `json`, `wxsend` captures only the WeChat window via `screencapture -l`,
  crops the header region (`WS_HEADER_*`), runs Vision OCR, and aborts (`exit 6`)
  with `Esc` cleanup if the observed title does not match `display_name`.
- **HID user-idle check**: queries `CGEventSourceSecondsSinceLastEventType` and
  aborts (`exit 7`) if keyboard/mouse idle time is below `WS_MIN_IDLE_SEC` (default `2.0s`),
  preventing focus fights with an active human user.
- **Timing & coordinate jitter**: applies bounded randomized timing (`WS_JITTER_PCT`,
  default `30%`) and small click-point offsets around input/send coordinates.
- **Window sanity checks**: refuses windows smaller than `900x600` (`exit 4`) or
  not frontmost after activation (`exit 5`).

### 2. Stateful outbound guardrails (`SendGuard` + `bridge.py`)

All outbound paths — both `POST /onebot` auto-replies and `POST /send` manual
sends — pass through an atomic SQLite (`BEGIN IMMEDIATE`, WAL mode, `0o600` file
permissions when `BRIDGE_STATE_FILE` is set) reservation gate:

- **Allowlist & blocklist**: `require_allowlist=1` by default (`ALLOWED_TARGETS`,
  with `filehelper` implicitly allowed unless explicitly in `BLOCKED_TARGETS`).
- **Group & payload filters**: `@chatroom` / `is_group=True` blocked unless
  `ALLOW_GROUPS=1`; rejects empty payloads, `[image]`, XML/sysmsg tags
  (`<msg`, `<?xml`, `<sysmsg`, `<`), and bodies exceeding `MAX_REPLY_LEN` (`500`).
- **Sliding-window intervals & quotas**:
  - `MIN_INTERVAL` (`10s` per-target) and `MIN_GLOBAL_INTERVAL` (`3s` across all targets)
  - `MAX_PER_MINUTE` (`3`), `MAX_PER_HOUR` (`25`), and `MAX_PER_DAY` (`120`, reset at local midnight)
- **Duplicate & broadcast suppression**: hashes normalized bodies over
  `DEDUPE_WINDOW_SECONDS` (`300s`), denying identical repeats to the same target
  (`duplicate_same_target`) or sends to a 3rd+ distinct target (`MAX_IDENTICAL_TARGETS=2`,
  `broadcast_suppressed`).
- **Quiet hours**: optional `QUIET_HOURS="HH:MM-HH:MM"` (supports overnight spans
  such as `"23:30-07:30"`, exempting `filehelper` when `QUIET_HOURS_EXEMPT_SELF=1`).
- **Circuit breaker & manual kill-switch**: consecutive transport failures reaching
  `CIRCUIT_BREAKER_THRESHOLD` (default `2`) automatically pause sending (`paused=1`);
  operators can also pause/resume anytime via `POST /control` or the dashboard.
- **Human-in-the-loop approval queue**: `APPROVAL_MODE=non_allowlist|all` holds
  matching sends in a pending queue (`/approvals`, `/approve`, `/reject`) until
  explicitly approved by an operator.
- **Humanized async delay**: auto-replies wait `REPLY_DELAY_MIN..MAX + len/REPLY_CHARS_PER_SEC`
  (capped at `REPLY_DELAY_CAP`) in `0.25s` slices and abort immediately if paused.

## Risk tiers — be honest about these

| Approach | Touches the client | Relative account risk |
| --- | --- | --- |
| Read-only local DB reader (wechat-mcp) | no | lowest |
| Synthetic UI events (`wxsend`, this repo) | no, external | low |
| Official APIs (WeCom / webhook to yourself) | no | none (compliant) |
| In-process hook / Frida (upstream `wechat_chatter`) | yes | medium-high |
| Simulated protocol client (iPad/Web reverse) | no, but fake client | highest |

> On macOS WeChat `4.2+` builds where both `NSWindowSharingNone` and missing AX sidebar rows are present, `wxsend` intentionally fails closed (`exit 6`) instead of sending blindly. Stay on WeChat `4.1.x` for `wxsend`, or use the official `ilink` Bot transport (`BRIDGE_TRANSPORT=ilink`).

Do **not** claim "100% safe" or "绝对不封号" anywhere, in the README or in forum
replies. Absolutes are both wrong and instantly discrediting.

## Rules of thumb

1. Smoke-test against **File Transfer / 文件传输助手** first, always.
2. Keep a strict per-target allowlist; never run `default_reply` against strangers.
3. Space real sends minutes apart during bring-up, and keep `CIRCUIT_BREAKER_THRESHOLD=2`.
4. Keep the account you experiment with separate from your main one.
5. When the circuit breaker pauses the queue, inspect the failure (e.g. OCR header
   mismatch or window resize) before resuming — do not auto-retry blindly.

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
