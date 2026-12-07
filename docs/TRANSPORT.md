# wxsend transport contract

`wxsend` is a one-shot stdin/stdout transport. It is deliberately dumb: read one
JSON request, verify window state & chat header via Vision OCR, drive the UI,
and print one JSON result. All policy (rules, allowlists, quotas, approvals)
lives in the caller (`SendGuard` / `bridge.py` / `wechat-mcp`).

## Commands

```
wxsend bounds                 # -> pid + wid + window rect (read-only)
wxsend header                 # -> single-window capture + Vision OCR header text (read-only)
wxsend verify "<expected>"    # -> match=true|false against normalized OCR header (exit 0 or 6)
wxsend open "<display name>"  # activate, open chat, OCR-verify header (unless WS_VERIFY_TARGET=off)
wxsend send "<body>"          # click input, paste, click Send
wxsend json                   # stdin JSON -> open + OCR-verify + send (transport mode)
```

## JSON mode

Stdin:

```json
{"idempotency_key":"k","target":"wxid_or_filehelper","display_name":"File Transfer","body":"hi"}
```

It uses `display_name` (or `metadata.display_name`) for the open and header
verification steps and falls back to `target`.

Stdout on success (exit `0`):

```json
{"state":"sent","target":"wxid_or_filehelper"}
```

Stdout on failure (plus diagnostic detail on stderr):

```json
{"state":"failed","target":"wxid_or_filehelper","detail":"header mismatch: expected=File Transfer observed=Other Chat","exit_code":6}
```

## Exit codes

| Code | Meaning |
| --- | --- |
| `0` | Success (`sent` / `bounds` / `header` / `verify` matched) |
| `2` | Bad CLI usage, invalid/empty stdin JSON, or missing `target`/`display_name`/`body` |
| `3` | No visible WeChat window found |
| `4` | WeChat window too small (`< 900x600` points) |
| `5` | WeChat is not frontmost after `activate` |
| `6` | Window capture / Vision OCR error or active chat header mismatch |
| `7` | User is actively using keyboard/mouse (`HID idle < WS_MIN_IDLE_SEC`) |

## Environment variables

### Behavior & safety controls

| Variable | Default | Description |
| --- | --- | --- |
| `WS_VERIFY_TARGET` | `ocr` | Set to `off` to skip Vision OCR header verification before sending (`open` and `json`) |
| `WS_OPEN_MODE` | `search` | `search` opens the target first; `current` skips search and verifies/sends into the currently open chat |
| `WS_USE_CMDF` | `1` | `1` focuses WeChat search with `Cmd+F`; `0` clicks `WS_SEARCH_DX/DY` instead |
| `WS_MIN_IDLE_SEC` | `2.0` | Minimum HID keyboard/mouse idle seconds required before acting (`0` disables; otherwise abort with exit `7`) |
| `WS_JITTER_PCT` | `30` | Timing jitter percentage around synthetic delays (clamped to `0..60`) |

### Window-relative offsets (points)

Calibrated for a `1437x986` window (recompute after resizing with `wxsend bounds`):

- Search box (when `WS_USE_CMDF=0`): `WS_SEARCH_DX=163`, `WS_SEARCH_DY=22` (from window top-left)
- Chat header OCR crop box: `WS_HEADER_DX=310`, `WS_HEADER_DY=8`, `WS_HEADER_W=520`, `WS_HEADER_H=56` (from window top-left)
- Input area: `WS_INPUT_DX=565`, `WS_INPUT_DYB=139` (from left / bottom)
- Send button: `WS_SEND_DXR=50`, `WS_SEND_DYB=34` (from right / bottom)

Use `wxsend header` after resizing or moving WeChat to confirm `header_box` reads the active chat title cleanly.

## Wiring into `bridge.py` or a reply pipeline

Via `bridge.py`:

```bash
BRIDGE_TRANSPORT=wxsend \
BRIDGE_STATE_FILE=./bridge-state.sqlite \
ALLOWED_TARGETS=filehelper \
  python3 src/bridge.py
```

Via an external pipeline:

```bash
wechat-mcp reply \
  --rules ./reply-rules.json \
  --transport-cmd "$PWD/wxsend json" \
  --interval 10
```

The pipeline fills `metadata.display_name` (rule `target_name` -> history resolver
-> raw session id), so `wxsend` opens and OCR-verifies the right chat.

## Caveats

- Needs **Accessibility** permission for the calling terminal/process to post CGEvent input.
- Needs **Screen Recording** permission for `header`, `verify`, and default `WS_VERIFY_TARGET=ocr`
  (`screencapture -l` on the single WeChat window).
- WeChat's login panel is Secure-Input protected — log in manually; `wxsend` only
  drives an already logged-in window.
- Search matches the **UI display name**; a raw wxid won't match. Set
  `display_name` / `target_name` to the localized contact title shown in the chat header.
- Every call activates WeChat and types into it, stealing focus for ~2-3s. `WS_MIN_IDLE_SEC`
  aborts if you recently moved the mouse or typed.
