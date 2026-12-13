# wxsend transport contract

`wxsend` is a one-shot stdin/stdout transport. It is deliberately minimal: read one
JSON request, serialize GUI access via an advisory `flock`, verify window state &
chat header (Vision OCR with optional Accessibility fallback), drive the official
WeChat UI, and print one JSON result. All outbound policy (rules, allowlists, quotas,
approvals) lives in the caller (`SendGuard` / `bridge.py` / `outbox.py` / `wechat-mcp`).

## Commands

```
wxsend bounds                    # -> pid + wid + window rect (read-only)
wxsend chats                     # -> JSON {"count","source":"ax"|"ocr","chats":[...]} (AX first, OCR text fallback)
wxsend header                    # -> header inspection (OCR with AX fallback in auto; read-only)
wxsend verify "<expected>"       # -> match=true|false against normalized header (exit 0 or 6)
wxsend open "<display name>"     # activate, open chat (header / AX / Vision OCR sidebar / search), verify header
wxsend send "<body>"             # focus input (AXTextArea or coords), paste, submit
wxsend stage "<body>"            # focus input, paste draft text without submitting
wxsend send-file <path...>       # validate, stage copies in 0700 tmpdir, open picker & send
wxsend json                      # stdin JSON -> open + verify + paste/attach (+ submit unless staged)
```

## JSON mode

Stdin:

```json
{"idempotency_key":"k","target":"filehelper","display_name":"File Transfer","body":"hi"}
```

Optional fields:

- `"attachments": ["/abs/path/photo.png"]` — 1 to 9 regular, non-empty, non-symlink files (total `<= 100 MiB`), validated via `lstat` before acquiring the GUI lock or touching focus. When `attachments` is provided, `body` may be empty.
- `"mode": "send" | "stage"` or `"draft_only": true` — stages text/attachments into the composer without pressing `Return` or clicking Send.

It uses `display_name` (or `metadata.display_name`) for the open and header
verification steps and falls back to `target`.

Stdout on success (exit `0`):

```json
{"state":"sent","target":"filehelper","verify_method":"ocr"}
```

In draft-only / `stage` mode (`"mode":"stage"`, `"draft_only":true`, or `WS_DRAFT_ONLY=1`), `wxsend` never presses `Return` or clicks Send and outputs:

```json
{"state":"staged","target":"filehelper","verify_method":"ax"}
```

Stdout on failure (plus diagnostic detail on stderr):

```json
{"state":"failed","target":"filehelper","detail":"header mismatch: expected=File Transfer observed=Other Chat","exit_code":6}
```

## Exit codes

| Code | Meaning |
| --- | --- |
| `0` | Success (`sent` / `staged` / `bounds` / `chats` / `header` / `verify` matched) |
| `2` | Bad CLI usage, invalid env value, invalid/empty stdin JSON, or invalid attachments |
| `3` | No visible WeChat window found |
| `4` | WeChat window too small (`< 900x600` points) |
| `5` | Accessibility permission missing, or WeChat is not frontmost after `activate` |
| `6` | Capture/OCR/AX verification failed, ambiguous/missing AX or OCR sidebar match, header mismatch, or `WS_OPEN_MODE=ocr chats` failure |
| `7` | User is actively using keyboard/mouse (`HID idle < WS_MIN_IDLE_SEC`) |
| `8` | Global advisory GUI `flock` busy / timed out (`WS_GUI_LOCK_TIMEOUT_SEC`) |

## Environment variables

### Behavior & safety controls

| Variable | Default | Description |
| --- | --- | --- |
| `WS_VERIFY_TARGET` | `auto` | `auto` tries single-window OCR first and falls back to AX header lookup if capture fails, image is blank/uniform (`non-shareable`), or OCR returns empty; `ocr` is strictly OCR-only; `ax` uses AX only; `off` skips verification |
| `WS_OPEN_MODE` | `auto` | For `auto` and `ocr` (when `WS_VERIFY_TARGET` != `off`), checks active header first. `auto` then tries AX `session_item_` (failing closed on ambiguous matches or AX verification failure), falls back to Vision OCR sidebar text lookup (`WS_SIDEBAR_*`, requires `WS_VERIFY_TARGET` != `off`) on AX no-rows or no-match, and falls back to search on OCR capture failure or no-match (never on ambiguous OCR matches). `ocr` requires `WS_VERIFY_TARGET` != `off`; `ax`, `ocr`, `search`, and `current` force one strategy |
| `WS_SUBMIT_MODE` | `return` | `return` posts keycode `36`; `click` clicks the Send button (`WS_SEND_DXR`/`WS_SEND_DYB`) |
| `WS_ATTACH_MODE` | `auto` | `auto` tries `Cmd+O` then falls back to `WS_ATTACH_DX`/`WS_ATTACH_DYB` click if Open panel does not appear; `cmdo` or `click` forces one method |
| `WS_DRAFT_ONLY` | `0` | Set to `1` to stage text/attachments without submitting |
| `WS_USE_CMDF` | `1` | `1` focuses WeChat search with `Cmd+F`; `0` clicks `WS_SEARCH_DX/DY` instead |
| `WS_CLICK_TITLEBAR` | `1` | `1` clicks titlebar (`WS_TITLEBAR_DX/DY`) after `activate` to ensure window focus |
| `WS_MIN_IDLE_SEC` | `2.0` | Minimum HID keyboard/mouse idle seconds required before acting (`0` disables; otherwise abort with exit `7`) |
| `WS_JITTER_PCT` | `30` | Timing jitter percentage around synthetic delays (clamped to `0..60`) |
| `WS_GUI_LOCK_PATH` | `~/.local/state/wechat-send-bridge/gui.lock` | Advisory `flock` lock file for mutating GUI commands (parent dir `0700`, file `0600`) |
| `WS_GUI_LOCK_TIMEOUT_SEC` | `30` | Seconds to wait on contended GUI lock before exiting with code `8` |
| `WS_GUI_LOCK_DISABLE` | `0` | Set to `1` to bypass the advisory GUI lock (not recommended for concurrent callers) |

### Window-relative offsets (points)

Calibrated for a `1437x986` window (recompute after resizing with `wxsend bounds`):

- Process targeting (optional, fail-closed for multi-instance setups): `WS_PID` (explicit WeChat PID; verified to be a WeChat/Weixin process or matching `WS_BUNDLE_ID`) and `WS_BUNDLE_ID` (exact bundle identifier; requires a single live matching instance unless paired with `WS_PID`)
- Titlebar focus click: `WS_TITLEBAR_DX=310`, `WS_TITLEBAR_DY=18` (from window top-left)
- Search box (when `WS_USE_CMDF=0`): `WS_SEARCH_DX=163`, `WS_SEARCH_DY=22` (from window top-left)
- Chat header OCR / AX box: `WS_HEADER_DX=310`, `WS_HEADER_DY=8`, `WS_HEADER_W=520`, `WS_HEADER_H=56` (from window top-left)
- Sidebar Vision OCR box: `WS_SIDEBAR_DX=56`, `WS_SIDEBAR_DY=56`, `WS_SIDEBAR_W` (defaults to `WS_HEADER_DX - WS_SIDEBAR_DX` when positive, else `254`), `WS_SIDEBAR_H` (defaults to `max(120, window height - WS_SIDEBAR_DY)`)
- Input area fallback (when `AXTextArea` lookup misses): `WS_INPUT_DX=565`, `WS_INPUT_DYB=139` (from left / bottom)
- Send button (when `WS_SUBMIT_MODE=click`): `WS_SEND_DXR=50`, `WS_SEND_DYB=34` (from right / bottom)
- Attachment picker (`WS_ATTACH_MODE=auto|cmdo|click`): `WS_ATTACH_DX=355`, `WS_ATTACH_DYB=170` (from left / bottom, hover-nudged before click)

Use `wxsend header` after resizing or moving WeChat to confirm `header_box` and `verify_method` read the active chat title cleanly.

## Local JSON Outbox (`src/outbox.py`)

`src/outbox.py` provides a pure-stdlib file queue (`queue/`, `archive/`, `failed/` in `0700` directories with `0600` JSON files and a single-drainer `fcntl.flock`):

```bash
python3 src/outbox.py enqueue --target filehelper --display-name "File Transfer" --body "hello"
python3 src/outbox.py list
python3 src/outbox.py status
python3 src/outbox.py drain
```

## Wiring into `bridge.py` or a reply pipeline

Via `bridge.py`:

```bash
BRIDGE_TRANSPORT=wxsend \
BRIDGE_STATE_FILE=./bridge-state.sqlite \
ALLOWED_TARGETS=filehelper \
  python3 src/bridge.py
```

`GET /status` exposes `transport`, `ilink_authenticated` (whether a local iLink bot token is loaded), `ilink_poller_running`, and `supports_stage` (true for `wxsend` and custom callables accepting `draft_only`) so callers such as `wechat-mcp` can inspect bridge health and capabilities over loopback without guessing.

Via an external pipeline:

```bash
wechat-mcp reply \
  --rules ./reply-rules.json \
  --transport-cmd "$PWD/wxsend json" \
  --interval 10
```

The pipeline fills `metadata.display_name` (rule `target_name` -> history resolver
-> raw session id), so `wxsend` opens and verifies the right chat.

## Caveats

- Needs **Accessibility** permission for the calling terminal/process to post CGEvent input and walk `AXUIElement` trees (`WS_OPEN_MODE=ax|auto`, `WS_VERIFY_TARGET=ax|auto`, and `AXTextArea` focus). Read-only `wxsend chats` falls back to Screen Recording Vision OCR when AX is unavailable or returns no rows (emitting `"source": "ocr"` with raw sidebar OCR text items and `"selected": false`).
- Needs **Screen Recording** permission for Vision OCR (`WS_VERIFY_TARGET=ocr`, OCR fallback in `auto`, `WS_OPEN_MODE=ocr`, and `wxsend chats` OCR fallback). On WeChat `4.1.60+` / `4.2+` `non-shareable` (`NSWindowSharingNone`) windows, single-window `screencapture -l` returns blank/uniform pixels (and region/Computer-Use captures skip the window to show the wallpaper behind it), so `WS_VERIFY_TARGET=auto` falls back to AX header verification (`verify_method="ax"`).
- On macOS WeChat `4.2+` builds (such as `4.2.1.12`) where WeChat combines `NSWindowSharingNone` with stripped AX `session_item_` / header nodes, **both** Vision OCR and AX verification fail closed (`exit 6`), and GUI automation attempts may trigger forced session logout / QR re-login. Do not bypass verification with `WS_VERIFY_TARGET=off` to send blindly; keep WeChat `4.1.x` for `wxsend` or switch to `BRIDGE_TRANSPORT=ilink`.
- WeChat's login panel is Secure-Input protected — log in manually; `wxsend` only drives an already logged-in window.
- AX sidebar matching only sees loaded `session_item_` rows (and WeChat 4.2+ Qt builds may omit AX rows altogether); `WS_OPEN_MODE=auto` falls back from AX to Vision OCR sidebar matching and then search (never falling back when duplicate exact/normalized matches are ambiguous).
- Attachment sending copies validated files into an isolated `0700` temp directory, uses `Cmd+Shift+G` in the Open panel, selects with `Cmd+A` + `Return`, and always removes the temp directory afterward.
- Every mutating call activates WeChat for ~2–3s. `WS_MIN_IDLE_SEC` aborts if a human recently moved the mouse or typed.
