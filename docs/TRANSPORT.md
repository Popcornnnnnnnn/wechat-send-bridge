# wxsend transport contract

`wxsend` is a one-shot stdin/stdout transport. It is deliberately dumb: read one
JSON request, drive the UI, print one JSON result. All policy (rules, allowlists,
idempotency) lives in the caller.

## Commands

```
wxsend bounds                 # -> pid + window rect (read-only)
wxsend open "<display name>"  # activate, click search, paste name, Return
wxsend send "<body>"          # click input, paste, click Send
wxsend json                   # stdin JSON -> open + send (transport mode)
```

## JSON mode

Stdin:

```json
{"idempotency_key":"k","target":"wxid_or_filehelper","display_name":"File Transfer","body":"hi"}
```

It uses `display_name` (or `metadata.display_name`) for the search step and falls
back to `target`. Stdout:

```json
{"state":"sent","target":"wxid_or_filehelper"}
```

Exit codes: `2` bad usage, `3` no WeChat window, `4` window too small,
`5` WeChat not frontmost after activate.

## Offsets

Window-relative points, calibrated for a 1437x986 window (tunable via env):

- search: `WS_SEARCH_DX=163 WS_SEARCH_DY=22` (from window top-left)
- input:  `WS_INPUT_DX=565 WS_INPUT_DYB=139` (from left / bottom)
- Send:   `WS_SEND_DXR=50 WS_SEND_DYB=34` (from right / bottom)

Recompute after a window resize with `wxsend bounds`; adjust `WS_*` if needed.

## Wiring into a reply pipeline

```bash
wechat-mcp reply \
  --rules ./reply-rules.json \
  --transport-cmd "$PWD/wxsend json" \
  --interval 10
```

The pipeline fills `metadata.display_name` (rule `target_name` -> history resolver
-> raw session id), so `wxsend` opens the right chat.

## Caveats

- Needs **Accessibility** permission for the process that runs `wxsend`.
- WeChat's login panel is Secure-Input protected — log in manually; `wxsend` only
  drives an already logged-in window.
- Search matches the **UI display name**; a raw wxid won't match. Set
  `target_name` when needed (the resolver may return a localized name).
- Every call activates WeChat and types into it, stealing focus for ~2-3s. Do not
  run it while you are using the Mac.
- `open`-by-search is not reliable yet: verify the active chat title before sending,
  or pre-open the chat yourself. Input + Send on an already-open chat is the part
  that is proven.
