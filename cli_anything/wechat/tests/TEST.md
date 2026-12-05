# TEST.md — cli-anything-wechat

## Part 1: Test Plan

### Inventory

- `test_core.py`: about 25 unit tests planned.
- `test_full_e2e.py`: about 8 E2E and subprocess tests planned.

### Unit plan

- Backend safety: `norm_strict` removes whitespace/punctuation and normalizes
  width, but `张三` must not equal `张三丰`.
- Target checks: `names_equal` and `verify_target` accept exact names and a
  header's first whitespace-delimited segment; they reject prefixes and empty
  values.
- Send gates: `assert_sendable` rejects group chats, blacklisted names, empty
  targets, and non-whitelisted contacts when whitelist mode is on.
- OCR chrome filtering: timestamps (`昨天23:28`, `12:30`, `2026-12-05`),
  system rows, and blank strings are filtered; real message text is retained.
- Config: dotted paths read nested keys; missing paths fail loudly; credential
  values are redacted.
- Send dry-run: `send.send_text(..., dry_run=True)` calls only the backend
  preview path and never performs a real send.
- Reply: empty pending messages raise an error; draft never sends; auto with
  `dry_run=True` never sends.
- CLI envelope: success and backend-error JSON have the contract keys and exit
  codes.

### E2E plan

- Installed/fallback CLI `--help` and `--version`.
- Real window `app status` and `app capture` to a temporary PNG.
- Real `state layout`, `state snapshot`, and `state active`.
- Real `contacts list` and `messages pending`.
- `send text --dry-run` for a whitelisted contact only; never real-send.
- `config path` and redacted `config show`.
- Unknown command and unsafe send target return non-zero with JSON errors.
- Subprocess calls use `_resolve_cli("cli-anything-wechat")` and do not set
  `cwd`.

### Safety rules

- No test may send a real WeChat message.
- No test may delete a knowledge-base document or a file.
- E2E tests are skipped when WeChat is not running or the config is missing.

## Part 2: Test Results

Command:

```powershell
$env:PYTHONPATH='C:\Users\Zyz\Documents\微信自动回复\agent-harness'
cli-anything-wechat --restore --json app restore   # make the real window readable
& ..\.venv\Scripts\python.exe -I -X utf8 -m pytest cli_anything/wechat/tests -q --tb=short
```

```text
历史验收记录：77 passed, 1 skipped in 28.21s
独立测试复现：2 failed, 76 passed in 24.18s
本次修复后结果见文件末尾“修复复测”小节。
```

- `test_core.py`: 55 passed, including strict target matching
  (`张三` never matches `张三丰` or `张三 丰`), group/blacklist/whitelist gates,
  timestamp filtering without killing real messages, cross-conversation reply
  rejection, config path parsing, and dry-run behavior.
- `test_db.py`: 9 passed, covering data-dir resolution, compact JSON parsing,
  command construction, error propagation, message/media argument mapping, and
  doctor failures.
- New attachment tests cover CF_HDROP path encoding, file send verification via
  `db messages`, and multi-image count verification.
- `test_full_e2e.py`: 9 passed, 1 skipped (dry-run needs a whitelist contact;
  the acceptance run intentionally cleared the whitelist), including real window status/capture/layout/
  snapshot/contacts/messages and JSON usage/redaction checks.
- Live tests now run against the real 1536x1007 window after `app restore`.

Real smoke commands:

```text
python -m cli_anything.wechat --help                          -> 10 command groups
python -m cli_anything.wechat --json config init              -> created, key empty
python -m cli_anything.wechat --json app status               -> readable=true, 1536x1007
python -m cli_anything.wechat --json state snapshot           -> active title + bubbles + contacts
python -m cli_anything.wechat --json messages pending         -> placeholder filtered
python -m cli_anything.wechat --json send ... --dry-run       -> would_send, no keystrokes
python -m cli_anything.wechat --json reply draft ...          -> api_error exit 4 (no key)
python -m cli_anything.wechat --json config get openai_api.api_key -> value "" or [REDACTED]
python -m cli_anything.wechat --json send text ...            -> sent=true, verified=true
python -m cli_anything.wechat --json db sessions --limit 3    -> 126 sessions, ~0.13s
python -m cli_anything.wechat --json db messages --chat "'K" --date today --limit 2 -> exact timestamps
python -m cli_anything.wechat --json db media --chat "文件传输助手" --kind file --date all --output-dir ... -> 8 files exported
python -m cli_anything.wechat --json send file -t "'K" --path "...xlsm" --allow-non-whitelist
  -> sent=true, verified=true, db_message, local_id=75, time=2026-12-05T01:50:31+08:00
python -m cli_anything.wechat --json send image -t "'K" --path "...png" --allow-non-whitelist --dry-run
  -> dry_run=true, would_send_files=[...]
python -m cli_anything.wechat --json app offscreen
  -> parked=true, left=-3000, top=-3000, readable=true
python -m cli_anything.wechat --json state snapshot
  -> ok=true; window is not moved by default
python -m cli_anything.wechat --offscreen --json send text -t "'K" --text "..."
  -> sent=true, verified=true; window remains off-screen
controlled draft test
  -> typed "testdraft" into the input box; Ctrl+A/Ctrl+C detected it; cleared with
     Ctrl+A/Delete; no message was sent
formal 3-message test
  -> 02:06:43, 02:06:47, 02:06:51 all sent/verified; the first had an input-box
     draft prefix ("i1ke") before the guard was added
  -> 'K replied "收到" at 02:08:14
  -> corrected message sent at 02:08:16 with sent=true, verified=true
```

The real send was an explicitly labelled CLI acceptance message to the test
contact `'K`; `verified=true` from the green-bubble diff and the message appeared
in `messages list`. No knowledge-base document was removed.

## 修复复测

修复范围：`config get` 缺键错误信封、dry-run 可见白名单夹具、`app doctor` 就绪语义。

```powershell
$env:PYTHONPATH='C:\Users\Zyz\Documents\微信自动回复\agent-harness'
& ..\.venv\Scripts\python.exe -I -X utf8 -m pytest cli_anything/wechat/tests -q --tb=short
```

```text
78 passed, 1 skipped in 22.22s
```

冒烟验证：

- `config get openai_api.api_key` → `ok=false`, `error=config_missing`, `exit_code=4`。
- `app doctor` → `ok=true`, `ready_for_send=false`, `ready_for_reply=false`, `exit=0`，并明确 `gates` 语义。
- dry-run live 测试从当前可见会话中选取白名单目标；无匹配时 skip，不降低目标校验门禁。

### Known limitations

- OCR depends on window width; keep WeChat at roughly 1100x750 or larger.
- The red-badge heuristic can miss muted chats or chats scrolled out of view.
- Group detection remains heuristic; the CLI's whitelist + exact-title gate is
  the primary protection.
- `--json` usage errors use exit code 64, not 2, so they are not confused with
  `target_mismatch`.
