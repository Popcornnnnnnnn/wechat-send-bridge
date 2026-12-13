# Official Tencent iLink / ClawBot Adapter (`src/ilink.py`)

This document describes the stdlib-only `src/ilink.py` adapter, its host-only allowlist security lock, mobile owner query commands, and explicit capability boundaries.

## 1. Boundaries (Read This First)

- **1:1 bot chat & push only:** Tencent's official iLink / ClawBot gateway (`https://ilinkai.weixin.qq.com`) delivers 1:1 bot messages (`getupdates`) and bot replies (`sendmessage` with `context_token` + `sendtyping`).
- **No direct group history or Moments access:** iLink **cannot** read your local WeChat desktop group history, Moments (`朋友圈`), Favorites, or encrypted local databases.
- **Loopback pairing for read queries:** Mobile owner queries (`/help`, `/unread`, `/open-loops`, `/summary`, `/find`, `/stats`, `/search`, `/dossier`, `/recalls`) work only by querying a separately running local `wechat-mcp` REST server bound to a loopback address (`ILINK_MCP_API_URL`).

## 2. QR Setup & Token Persistence

`src/ilink.py`, `src/bridge.py`, `src/guard.py`, and `src/outbox.py` require **Python 3.9+ stdlib only** and run natively on **macOS, Linux, and Windows** (`wxsend` is macOS-only; use `BRIDGE_TRANSPORT=ilink` or `onebot` on Windows).

1. Start QR login (`GET /ilink/bot/get_bot_qrcode?bot_type=3`):

   **macOS / Linux (bash/zsh):**
   ```bash
   ILINK_TOKEN_FILE=./ilink-token.json python3 src/ilink.py qr-login --open
   ```

   **Windows (PowerShell):**
   ```powershell
   $env:ILINK_TOKEN_FILE = ".\ilink-token.json"
   python src\ilink.py qr-login --open
   ```
   Pass `--open` to validate the `https://` QR URL and launch it in your default browser automatically, or `--json` for machine-readable NDJSON progress. Or invoke programmatically via `ILinkClient(ILinkConfig(...)).start_qr_login()` and `poll_qr_status()`.
2. Scan the QR code with the WeChat mobile app and confirm.
3. On confirmation (`status == "confirmed"`), `ILinkClient` writes the token JSON (`bot_token`, `ilink_bot_id`, `ilink_user_id`, `baseurl`) atomically via `tempfile` + `os.replace` (with **`0600`** permissions on POSIX).
4. Start the local bridge and dashboard (`http://127.0.0.1:36060/`):

   **macOS / Linux:**
   ```bash
   BRIDGE_TRANSPORT=ilink ILINK_TOKEN_FILE=./ilink-token.json python3 src/bridge.py
   ```

   **Windows (PowerShell):**
   ```powershell
   $env:BRIDGE_TRANSPORT = "ilink"
   $env:ILINK_TOKEN_FILE = ".\ilink-token.json"
   python src\bridge.py
   ```

### Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `BRIDGE_TRANSPORT` | `onebot` | Set `ilink` to send outbound messages via `ILinkClient.send_text` under `SendGuard` |
| `ILINK_BASE_URL` | `https://ilinkai.weixin.qq.com` | Official iLink API base URL |
| `ILINK_TOKEN_FILE` | unset | Path to `0600` JSON file storing `bot_token` |
| `ILINK_STATE_DB` | falls back to `BRIDGE_STATE_FILE` or `:memory:` | SQLite DB path (`0600`) for `getupdates` cursor, `context_token` cache, and `ilink_pending_senders` |
| `ILINK_POLL_TIMEOUT_SECONDS` | `35` | Long-poll HTTP timeout for `/ilink/bot/getupdates` |
| `ILINK_POLL` | `0` | Set `1` when running `src/bridge.py` to run background `getupdates` polling |
| `ILINK_MCP_API_URL` | unset | Local `wechat-mcp` REST base URL (**strictly restricted to `127.0.0.1`, `localhost`, or `[::1]`**) |
| `ILINK_MCP_API_TOKEN` | empty | Bearer token for `ILINK_MCP_API_URL` |
| `ILINK_MAX_REPLY_LEN` | `1200` | Maximum reply characters formatted for owner query responses |
| `ILINK_LANG` | `en` | Owner command reply language (`en` or `zh`); Chinese command aliases (`/帮助`, `/未读`, `/待办`, `/总结`, `/查找`, `/搜索`, `/档案`, `/撤回`, `/统计`) also auto-reply in Chinese |
| `BRIDGE_SEND_MODE` | `send` | `send` or `stage` (draft-only staging applies to `wxsend`; `ilink` rejects `draft_only=true`) |

## 3. Host-Only Out-of-Band Allowlist Lock (Prompt-Injection Defense)

Inbound iLink traffic is untrusted by default:

1. **Strict quarantine:** Any inbound message from a `sender_id` not explicitly in the approved allowlist is written only to SQLite `ilink_pending_senders` (`sender_id`, `display_name`, `first_seen_at`, `last_seen_at`, `message_count`, `last_preview` truncated & secret-redacted, `status='pending'`).
2. **No routing & no self-approval:** Quarantined messages are **never** passed to auto-reply rules (`BridgeApp.handle_event`), **never** passed to `handle_owner_command`, and **never** allowed to self-approve via any chat text (`"approve me"`, `"/approve"`, etc.).
3. **Out-of-band host approval only:** Operators inspect and act only on localhost (`127.0.0.1` / `::1`):
   - `GET /ilink/pending` — lists `pending`, `approved`, and `blocked` senders (supports `?status=pending|approved|blocked|all`).
   - `POST /ilink/approve` with `{"sender_id": "..."}` — sets `status='approved'` in SQLite and adds `sender_id` to `SendGuard`'s persistent allowlist (`target_overrides`).
   - `POST /ilink/reject` with `{"sender_id": "..."}` — sets `status='blocked'` in SQLite and adds `sender_id` to `SendGuard`'s persistent blocklist. Subsequent messages from blocked senders remain `blocked` and are never re-promoted to `pending`.
   - The `bridge.py` dashboard (`http://127.0.0.1:36060/`) surfaces **Pending iLink Senders** with XSS-escaped previews and Approve / Reject controls.

## 4. Owner-Only Mobile Query Commands

Once an owner `sender_id` is in the approved allowlist (via `ALLOWED_TARGETS` or `POST /ilink/approve`), sending commands over iLink invokes `handle_owner_command`:

| Command | Local MCP Query | Notes |
| --- | --- | --- |
| `/help` | — | Lists available owner-only mobile assistant commands |
| `/unread [n]` | `GET /api/unread?limit=n&preview_messages=2` | Returns unread chats count and latest message snippets |
| `/open-loops [days]` | `GET /api/open-loops?days=14&limit=10` | Alias: `/loops`; lists unanswered questions, `@mentions`, and commitments |
| `/summary <chat>` | `GET /api/sessions/resolve` + `GET /api/chats/<session>/messages` | Resolves DM/group cleanly and formats recent messages |
| `/find <query>` | `GET /api/index/search?mode=hybrid` | Hybrid semantic + FTS5 search; falls back to `/api/search` cleanly |
| `/stats` | `GET /api/stats` | Returns chat, message, contact, and shard counts |
| `/search <query>` | `GET /api/search?q=...&limit=10` | Returns top bounded snippet matches |
| `/dossier <name>` | `GET /api/dossier/<name>?days=90&max_messages=20` | Returns contact summary, DM/group counts, recalls, and open loops |
| `/recalls [session]` | `GET /api/recalls?limit=10` | Lists preserved recalls if exposed by the local MCP API |

Security controls on owner queries:
- **Loopback SSRF prevention:** `ILINK_MCP_API_URL` rejects any non-loopback host (including external domains, cloud metadata IPs, userinfo `@` tricks, and non-bracketed IPv6) and disables HTTP 3xx redirects.
- **Secret redaction & bounds:** Credential patterns (`Bearer` tokens, API key prefixes, private keys, and active runtime tokens) are scrubbed before formatting, XML-like prefixes are neutralized, and total length is capped to `min(ILINK_MAX_REPLY_LEN, MAX_REPLY_LEN)`.
- **SendGuard enforcement:** Every reply passes through `SendGuard.check_and_reserve` and `record_outcome` (enforcing quotas, intervals, dedupe, quiet hours, and circuit breaker).
- **Typing & context tokens:** `ILinkClient` maintains a thread-safe per-peer `context_token` cache (also persisted in SQLite) and uses it automatically on `send_text`, while `send_typing` obtains and caches `typing_ticket` via `/ilink/bot/getconfig`.
