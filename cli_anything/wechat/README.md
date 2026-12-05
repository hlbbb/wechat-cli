# cli-anything-wechat

Agent-native CLI for the Windows WeChat desktop installation used by
WeChat-AI-AutoReply v1.2.1. It reads the real window through the upstream
capture/OCR stack and never reimplements the vision engine.

## Install

Use the project virtual environment so the upstream dependencies are available:

```powershell
cd C:\Users\Zyz\Documents\微信自动回复\agent-harness
& ..\.venv\Scripts\python.exe -m pip install -e .
& ..\.venv\Scripts\python.exe -m cli_anything.wechat --help
```

The installed command is `cli-anything-wechat`. `python -m cli_anything.wechat`
is the module fallback.

## Configure

The CLI reads the same `wechat_config_dev.json` as the desktop bot. Copy the
example once and fill in the API key and whitelist:

```powershell
cli-anything-wechat --json config init
```

`db` commands additionally require `wchat-core-min` in the same `.venv`:

```powershell
& ..\.venv\Scripts\python.exe -m pip install -e C:\Users\Zyz\Documents\projects\wechat-core-min
```

Use `--home PATH` to point at another WeChat-AI-AutoReply installation. The
folder must contain `wechat_ai_bot_dev.py`.

```powershell
cli-anything-wechat --home C:\path\to\WeChat-AI-AutoReply --json config path
```

Credentials are redacted by `config show` and `config get`; `[REDACTED]`
replaces API keys, tokens, secrets, passwords, and authorization values.

## Commands

```text
cli-anything-wechat [--json] [--home PATH] [--offscreen] [--restore] [--dry-run] <group> <command>

app      status | restore | capture -o PATH | doctor
state    snapshot | layout | active
contacts list | open NAME
messages list [--limit N] | pending
send     text -t NAME --text TEXT [--dry-run]
         file -t NAME --path FILE [--dry-run]
         image -t NAME --path IMG [--path IMG ...] [--dry-run]
reply    draft -t NAME [--text TEXT] | auto -t NAME [--dry-run]
kb       list | add PATH | search QUERY | remove DOC_ID
daemon   start | stop | status | logs [--limit N]
config   show | get KEY | set KEY VALUE | path | init [--force]
db       accounts | sessions | messages | media | contacts | group-members | doctor
repl
```

Running without a subcommand opens the REPL. The REPL supports `help` and
`exit` (or `quit`) and forwards the root `--json`, `--home`, and `--dry-run`
options to each command.

## Examples

```powershell
cli-anything-wechat --json app status
cli-anything-wechat --json app restore
cli-anything-wechat --json app offscreen
cli-anything-wechat --json state snapshot
cli-anything-wechat --json app capture -o .\wechat-window.png
cli-anything-wechat --json app doctor

cli-anything-wechat --json state snapshot
cli-anything-wechat --json state layout
cli-anything-wechat --json state active

cli-anything-wechat --json contacts list
cli-anything-wechat --json messages pending
cli-anything-wechat --json messages list --limit 10

cli-anything-wechat --json send text -t "好友备注A" --text "收到，稍后回复你"
cli-anything-wechat --json send text -t "好友备注A" --text "测试" --dry-run
cli-anything-wechat --offscreen --json send file -t "好友备注A" --path ".\report.xlsm" --allow-non-whitelist
cli-anything-wechat --offscreen --json send image -t "好友备注A" --path ".\a.png" --path ".\b.jpg" --allow-non-whitelist
cli-anything-wechat --json reply draft -t "好友备注A"
cli-anything-wechat --json reply auto -t "好友备注A" --dry-run

cli-anything-wechat --json kb list
cli-anything-wechat --json kb add .\notes.md
cli-anything-wechat --json kb search "退货政策"
cli-anything-wechat --json kb remove DOC_ID

cli-anything-wechat --json daemon status
cli-anything-wechat --json daemon logs --limit 50
cli-anything-wechat --json config path
cli-anything-wechat --json config init
cli-anything-wechat --json config get openai_api.model
cli-anything-wechat --json config set check_interval_seconds 1.0

cli-anything-wechat --json db accounts
cli-anything-wechat --json db sessions --query "张三" --limit 10
cli-anything-wechat --json db messages --chat "张三" --date today --limit 50
cli-anything-wechat --json db media --chat "张三" --kind image --date today --output-dir .\exports
```

Successful JSON is a single line:

```json
{"ok": true, "command": "state.snapshot", "data": {"active_title": "好友备注A"}, "meta": {"elapsed_ms": 812.4}}
```

Failures are also a single line and use the process exit code:

```json
{"ok": false, "command": "send.text", "error": "target_mismatch", "message": "Refusing to send: ...", "exit_code": 2}
```

## Exit Codes

| Code | Meaning |
| --- | --- |
| 0 | Success |
| 1 | General failure, send failure, unsupported operation |
| 2 | Target mismatch or safety refusal |
| 3 | WeChat window not found, minimized, or off-screen (`app restore` fixes it) |
| 4 | Missing config, API error, or local database unavailable |
| 64 | Command-line usage error (JSON envelope still emitted with `--json`) |

## Safety Model

- **Strict target matching.** `normalize` must be exactly equal before a name
  is accepted. `张三` never matches `张三丰`; the upstream prefix-tolerant
  matcher is not used for write paths.
- **Header re-verification.** Before sending, the active chat header is captured
  and OCR'd again. A mismatch aborts with exit code 2.
- **Group chats are rejected.** `send` and `reply auto` refuse any target that
  the upstream heuristic identifies as a group.
- **Whitelist and blacklist gates.** With `whitelist_mode=true`, only exact
  whitelist entries are sendable. Blacklisted service accounts are refused.
- **Dry-run never writes.** Root `--dry-run` and command `--dry-run` validate
  without sending, switching contacts, starting/stopping the daemon, or writing
  config.
- **Window readability is explicit.** A minimized/off-screen WeChat window
  returns `wechat_not_readable` (exit 3); run `app restore` first. The CLI never
  returns empty OCR data as if it were a successful read.
- **`--restore` only when you want to see WeChat.** It brings the window back
  on screen before the command. Unattended callers should omit it.
- **The window stays where you put it by default.** Commands do not move
  WeChat. Use `--offscreen` to park it at `-3000,-3000` for background work,
  and `--restore` (or `app onscreen`) only when you want to see it.
- **`app doctor` separates diagnostics from write gates.** `ok` only means core
  checks passed. `ready_for_send` additionally requires a configured API key;
  `ready_for_reply` additionally requires a usable knowledge base. A missing key
  keeps exit code 0 but leaves both ready flags false, so agents must check the
  exact flag before sending.
- **Attachments are verified in the database.** `send file` and `send image`
  paste real file paths as `CF_HDROP`, press Enter, then poll the local database
  for the new file/image message and return `verified=true` with its time and
  `local_id`.
- **Input-box draft guard.** Before pasting, the CLI runs Ctrl+A/Ctrl+C and reads
  the selection from the clipboard. If the box contains any draft, the send is
  aborted with `send_failed` instead of appending or corrupting the message.
- **Whitelist override is explicit.** `--allow-non-whitelist` is required to
  send to a contact outside the whitelist; group and blacklist checks still
  apply.
- **Delete goes to the recycle bin.** `kb remove` uses Send2Trash. If Send2Trash
  is unavailable, deletion is refused; no `os.remove`/`del` fallback exists.
- **Upstream files stay read-only.** All upstream access goes through
  `utils/wechat_backend.py`.

## Privacy

`reply draft` and `reply auto` send the incoming message, optional images, and
knowledge-base context to the OpenAI-compatible endpoint configured in
`wechat_config_dev.json`. Review the endpoint, model, and whitelist before
enabling automatic replies.

## Sending Files and Images

```powershell
# One file
cli-anything-wechat --offscreen --json send file -t "'K" --path ".\report.xlsm" --allow-non-whitelist

# One or more images
cli-anything-wechat --offscreen --json send image -t "'K" --path ".\a.png" --path ".\b.jpg" --allow-non-whitelist

# Rehearse without pressing Enter
cli-anything-wechat --offscreen --json send file -t "'K" --path ".\report.xlsm" --allow-non-whitelist --dry-run
```

The CLI puts the real paths on the Windows clipboard as `CF_HDROP`, pastes them
into the verified chat, presses Enter, then polls `db messages` for the new
`file`/`image` message. A successful result contains `sent=true`,
`verified=true`, the message time, and `local_id`. If the database does not
show the message before the timeout, the result is `verified=false` with
`retryable=false`; check the chat manually instead of blindly retrying.

## Local Database (History, Images, Files)

Screen OCR (`state` / `messages`) only sees the currently visible chat window.
For history, exact timestamps, original images, and original files, use the
`db` commands. They call the local `wchat-core-min` reader, which decrypts the
SQLCipher databases on this machine and never uses the network.

```powershell
# Discover the account and data dir
cli-anything-wechat --json db doctor
cli-anything-wechat --json db accounts

# Search chats and read exact history
cli-anything-wechat --json db sessions --query "张三"
cli-anything-wechat --json db messages --chat "张三" --date today --limit 200
cli-anything-wechat --json db messages --chat "12345678@chatroom" --days 7 --limit 200

# Export original attachments
cli-anything-wechat --json db media --chat "张三" --kind image --date today --output-dir .\exports
cli-anything-wechat --json db media --chat "张三" --kind file --date all --output-dir .\exports

# Re-decrypt the latest WAL after new messages arrive
cli-anything-wechat --json db messages --chat "张三" --date today --refresh
```

Data directory resolution: `--data-dir` → `WCHAT_DATA_DIR` → `wchat_data_dir`
in `wechat_config_dev.json` → common local paths. The folder must contain
`account_keys.json` and `databases/`.

**OCR vs database**

| Need | Use | Latency |
| --- | --- | --- |
| Current window, unread at a glance | `state snapshot` / `messages pending` | ~5–7s |
| History, exact time, group sender | `db messages` | ~0.1–0.3s |
| Original image/file | `db media` | ~0.2–1s |
| Send a message | `send text` / `reply auto` | ~2–4s |
