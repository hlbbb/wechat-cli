---
name: "cli-anything-wechat"
description: "Read WeChat conversations and unread messages, send text after strict target verification, generate AI replies, manage the knowledge base, and control the auto-reply daemon on Windows. Trigger phrases: 微信自动回复 CLI, 读微信消息, 给微信好友发消息."
---

# cli-anything-wechat

Agent-native CLI for the local Windows WeChat-AI-AutoReply installation. It
captures the real WeChat window, reuses the upstream OCR/send stack, and adds
strict safety gates for agent use.

## Requirements

- Windows with WeChat 4.x logged in.
- Python 3.10+ and the project `.venv`.
- `wchat-core-min` installed for `db` commands, with a data dir containing
  `account_keys.json` and `databases/`.
- `wechat_config_dev.json` with `openai_api.api_key` and a whitelist.
- Install: `pip install -e C:\Users\Zyz\Documents\微信自动回复\agent-harness`

## Command Surface

| Command | Purpose |
| --- | --- |
| `app status` | Window presence, hwnd, version, size |
| `app restore` | Restore a minimized/off-screen window so OCR can work |
| `app capture -o PATH` | Save a PNG and return path/width/height/sha256 |
| `app doctor` | Window, capture, layout, OCR, config, API key, KB checks |
| `state snapshot` | Active title, layout, bubbles, pending, contacts, warning |
| `state layout` | Calibrated layout numbers only |
| `state active` | Active title and whitelist hit |
| `contacts list` | Sidebar names, y positions, red badges |
| `contacts open NAME` | Switch conversation and verify the header |
| `messages list --limit N` | Recent bubbles with `role` of `me` or `them` |
| `messages pending` | Incoming messages after the last outgoing bubble |
| `send text -t NAME --text TEXT` | Strict check, send, green-bubble verification |
| `send text ... --dry-run` | Validate and return `would_send` only |
| `send file -t NAME --path FILE` | Attach a file via CF_HDROP, send, verify in the local DB |
| `send image -t NAME --path IMG` | Attach one or more images, send, verify in the local DB |
| `reply draft -t NAME [--text TEXT]` | Generate a draft; never send |
| `reply auto -t NAME` | Read pending, generate, send |
| `kb list` | List indexed documents |
| `kb add PATH` | Add a local document |
| `kb search QUERY` | Search with the configured mode |
| `kb remove DOC_ID` | Remove via recycle bin only |
| `daemon start/stop/status/logs` | Control the upstream bot loop |
| `config path/show/get/set/init` | Read or write config; `init` creates a safe starter file |
| `db accounts` | Local accounts and whether decryption keys exist |
| `db sessions --query --limit` | Search chats from the local database |
| `db messages --chat --date --limit` | Exact history with timestamps and senders |
| `db media --chat --kind --output-dir` | Export original images/files |
| `db contacts --query` | Contact lookup |
| `db group-members --chat` | Group member list |
| `db doctor` | Check data dir and `wchat-core-min` |
| `repl` | Interactive mode (default when no subcommand) |

## JSON Usage

Put `--json` before the command group:

```powershell
cli-anything-wechat --json state snapshot
cli-anything-wechat --restore --json messages pending
```

Success:

```json
{"ok": true, "command": "messages.pending", "data": {"count": 1, "combined": "在吗"}, "meta": {"elapsed_ms": 412.7}}
```

Failure:

```json
{"ok": false, "command": "send.text", "error": "target_mismatch", "message": "Refusing to send: ...", "exit_code": 2}
```

Error codes are fixed: `wechat_not_found`, `wechat_not_readable`,
`target_mismatch`, `config_missing`, `config_invalid`, `api_error`, `send_failed`,
`unsupported`, `db_unavailable`, `db_error`, `internal_error`.

## Agent Workflow

1. Run `app doctor` or `app status` first; stop if WeChat is not running.
   Commands leave WeChat where the user put it. For background work, pass
   `--offscreen` to park it at `-3000,-3000`; use `app onscreen` or
   `--restore` only when the user wants to see WeChat.
2. For history, exact timestamps, group senders, images, or files, use
   `db doctor` → `db sessions` → `db messages` / `db media`. This reads the
   local decrypted database and is much faster and more complete than OCR.
3. For the currently visible window only, run `state snapshot` and check
   `ocr_warning`. A narrow window can truncate message text.
4. Use `messages pending` for a quick live unread check.
5. Use `reply draft` for review, or `reply auto --dry-run` to inspect the
   generated text without sending.
6. Only call a real send when the user explicitly asks. Prefer exact contact
   names from `contacts list`, and keep the contact in the whitelist.
   For a one-off send outside the whitelist, pass `--allow-non-whitelist`;
   group and blacklist checks still apply.
7. Treat `target_mismatch` as a hard stop. Do not retry with a prefix or a
   guessed name.
8. For KB deletion, pass the document id from `kb list`; never delete files
   directly.

## Exit Codes

| Code | Meaning |
| --- | --- |
| 0 | Success |
| 1 | General/send/unsupported failure |
| 2 | Target mismatch or safety refusal |
| 3 | WeChat window not found, minimized, or off-screen |
| 4 | Config missing, API error, or local database unavailable |
| 64 | CLI usage error (JSON envelope is still emitted with `--json`) |

## Safety

- Exact normalized name equality; `张三` never matches `张三丰`.
- Group chats and blacklisted targets are refused.
- Header is re-read immediately before sending.
- `--dry-run` performs no send, switch, daemon action, or config write.
- Before pasting, the CLI reads the input box through Ctrl+A/Ctrl+C and aborts
  if a draft exists, so automated text is never appended to the user's draft.
- File/image sends use CF_HDROP and are verified by polling the local database;
  `verified=false` means check manually, do not blindly retry.
- KB deletion uses Send2Trash; no permanent-delete fallback.
- `reply draft/auto` sends message context to the configured API endpoint.
- `db` reads are local-only and never touch the network.
