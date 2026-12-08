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
- Window safety: default sends never call `temporary_offscreen`,
  `park_offscreen`, `ShowWindow`, `bring_onscreen`, or `activate_wechat`, and
  never unminimize a minimized WeChat. If UIA cannot read the input, the send
  fails closed.
- Foreground opt-in: `send text --foreground` and `send file/image --foreground`
  also require `allow_foreground_send=true` in `wechat_config_dev.json`;
  without it the CLI raises `send_failed` before touching the window.
- Contact switching: `open_contact` defaults to OCR sidebar + PostMessage. UIA
  search (`ValuePattern.SetValue`) is opt-in via `allow_transient_focus=true`
  because it can briefly focus WeChat.
- `restore_window` restores a minimized/off-screen window and reports
  `foreground_restored` after returning focus to the previous window.
- `park_offscreen` (explicit `--offscreen`) also returns focus to the window
  that was foreground before parking.
- Background send: a failed background text send never calls the legacy
  foreground fallback unless `--foreground` is explicitly passed **and**
  `allow_foreground_send=true`. A successful background send restores focus if
  WeChat takes it.
- Attachment sends: `send_attachment` rejects the legacy foreground path by
  default, so file/image sends cannot silently steal focus. A real attachment
  send requires both `--foreground` and `allow_foreground_send=true`; image
  verification accepts `kind=file` when its text matches the filename sent in
  this batch.
- Dry-run window state: `send.send_text(..., dry_run=True)` does not enter the
  temporary-offscreen context.
- Reply: empty pending messages raise an error; draft never sends; auto with
  `dry_run=True` never sends; `allow_non_whitelist` is passed to both the send
  gate and the final text send.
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

## 2026-12-07 严格无感实测

微信最小化、前台为 `330634` 时：

- 默认 `send text`：exit 1 `background_unavailable`，1.91s；293 次前台采样微信 0 次，窗口矩形不变。
- 默认 `send file`：exit 1 `background_unavailable`，0.60s；未读取/移动窗口。
- 仅传 `--foreground`（未开 `allow_foreground_send`）：`send text`/`send file` 均 exit 1 `send_failed`，0.60s/0.13s；123 次采样微信 0 次前台，窗口仍最小化。
- 结论：默认路径和“只传 `--foreground`”都不会弹窗、抢焦点或移动窗口；真实成功发送需先手动恢复微信。

### 热键守护进程

- `hotkey start` 返回 `running=true`、pid `5724`；`Ctrl+Shift+J` 被守护进程注册（`RegisterHotKey` 返回 1409）。
- 第一次按下：离屏 `-2400,-2400` → `(410,173)`，`activated=true`，微信前台。
- 第二次按下：回到离屏，前台恢复为用户窗口 `1181998`，`foreground_restored=true`。
- 日志：`%LOCALAPPDATA%\cli-anything-wechat\hotkey.log` 记录 `onscreen`/`offscreen` 两次 action。

### 真实发送三件套

- 文本：`local_id=131`，`kind=text`，后台路径；357 次前台采样微信 0 次。
- 图片：`local_id=132`，`kind=image`，`verified=true`，`foreground_restored=true`。
- 文件：`local_id=133`，`kind=file`、`file_ext=txt`，`verified=true`，`foreground_restored=true`。
- 发送后 `app toggle` 将窗口收回 `-3000,-3000`，前台恢复为用户窗口 `1181998`。

### 隐藏文件对话框附件

- 图片：`local_id=134`，`kind=image`，`hidden_dialog=true`，`verified=true`。
- 文件：`local_id=135`，`kind=file`、`file_ext=txt`，`hidden_dialog=true`，`verified=true`。
- 主窗口物理位置保持 `(2580,20,1229×806)`，在所有显示器右侧外，未回到桌面。
- 修复 Per-Monitor DPI 感知后，`GetWindowRect` 与 `GetSystemMetrics` 统一为物理像素。

### 输入框防误发

- 附件前检查输入框为空；附件后、按 Enter 前再次读取 UIA/OCR。
- 实测向 `'K` 输入框注入 `jix` 后执行默认 `send file`：exit 1
  `send_failed`（already contains content），数据库 total 不变，未按 Enter。
- 测试后清空输入框；窗口仍保持 `(2580,20)` 离屏。
- 成功附件结果新增 `attachment_only=true`、`text_check=empty`。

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

窗口策略修复后的定向单测：

```powershell
$env:PYTHONPATH='C:\Users\Zyz\Documents\微信自动回复\agent-harness'
& 'C:\Users\Zyz\Documents\微信自动回复\.venv\Scripts\python.exe' -I -X utf8 -m pytest cli_anything/wechat/tests/test_core.py -q --tb=short
```

```text
62 passed in 0.62s
```

本轮没有真实发送文本、文件或图片；没有启动常驻守护；没有删除或覆盖用户文件。

## 真实发送复测修复（2026-12-05）

修复范围：默认发送不再临时离屏/移动/激活微信；PrintWindow 空图短重试；
`app restore` 与后台文本发送归还前台焦点；图片校验接受文件名命中的
`kind=file`；`reply draft/auto` 增加一次性白名单放行。

新增/更新单测覆盖：

- 默认 `send text/file/image` 不调用 `temporary_offscreen`、`park_offscreen`
  或 `activate_wechat`；`--dry-run` 同样不碰窗口。
- `restore_window` 恢复可见后调用 `restore_user_foreground` 并返回
  `foreground_restored=true`。
- 显式 `park_offscreen` 在把微信停到 `-3000,-3000` 后，也会把焦点还给调用前
  的前台窗口。
- 后台文本发送期间微信抢到前台时，发送结束把焦点还给原窗口并报告
  `foreground_before/after/restored`。
- 1×1 PNG 等被微信记为 `kind=file` 的图片，在 `text` 命中本次文件名时
  `verified=true`；文件名不匹配的 `kind=file` 不会被误认。
- `reply auto` 把 `allow_non_whitelist=True` 透传给 `assert_sendable` 和
  `send_text`。

验证命令与结果：

```powershell
& ..\.venv\Scripts\python.exe -I -X utf8 -m py_compile `
  'cli_anything\wechat\core\send.py' `
  'cli_anything\wechat\core\reply.py' `
  'cli_anything\wechat\utils\wechat_backend.py' `
  'cli_anything\wechat\wechat_cli.py'

$env:PYTHONPATH='C:\Users\Zyz\Documents\微信自动回复\agent-harness'
& ..\.venv\Scripts\python.exe -I -X utf8 -m pytest cli_anything/wechat/tests/test_core.py -q
& ..\.venv\Scripts\python.exe -I -X utf8 -m pytest -q
```

```text
py_compile: passed
test_core.py: 69 passed in 1.09s
full pytest: 86 passed, 8 skipped in 2.45s
```

8 个 skip 均来自 `test_full_e2e.py` 的真实窗口用例：当前微信窗口处于
最小化/离屏状态（`-32000,-32000`），`_live_ready()` 判定不可读，因此未执行
真实抓图/OCR。本轮没有调用 `app restore` 改变窗口状态，也没有真实发送。

仍未验证的真实行为：

- 连续 10 次默认文本发送时微信是否始终不抢前台，以及焦点归还是否稳定。
- PrintWindow 空图 3 次短重试对真实 `wechat_not_found` 的降低幅度。
- 1×1 PNG 在真实本地库中是否确实以 `kind=file` + 文件名入库并通过验证。
- `reply auto --allow-non-whitelist` 对真实联系人 `'K` 的完整发送链路。

冒烟验证：

- `config get openai_api.api_key` → `ok=false`, `error=config_missing`, `exit_code=4`。
- `app doctor` → `ok=true`, `ready_for_send=false`, `ready_for_reply=false`, `exit=0`，并明确 `gates` 语义。
- dry-run live 测试从当前可见会话中选取白名单目标；无匹配时 skip，不降低目标校验门禁。

## 复审补修（2026-12-05）

修复范围：发送失败路径统一归还前台、焦点恢复竞态保护、UIA 基础设施失败不切
会话、显式离屏不再用 `SW_RESTORE`、PrintWindow 全黑图重试、数据库回执过滤
outgoing 与图片 `file_ext`、`temporary_offscreen` 保留 with 体原始异常、CLI
不再因 `cli_default_offscreen=true` 自动停靠 `send`/`reply`。

新增/更新单测覆盖：

- `_send_text_background` 从取 hwnd 后整个流程进 `try/finally`；`open_contact`
  抛错时仍归还前台；UIA 基础设施失败不调用 `open_contact`；成功结果含
  `foreground_restored`。
- `_restore_user_foreground` 在当前前台已不是微信时不抢回；`previous==0` 且
  当前微信时返回 `false`；`previous==微信` 返回 `true`。
- `park_offscreen` 最小化时使用 `SW_SHOWNOACTIVATE`（4），并在意外抢前台后
  归还。
- `capture` 对全黑图连续重试 3 次；三次仍黑抛 `wechat_not_found`。
- 数据库回执只接受 `sender == "我"` 或 `sender_username == account`；incoming
  同文本不算 verified；图片 `kind=file` 必须有图片 `file_ext`；同名非图片/
  incoming 同名图片不算 verified。
- `temporary_offscreen` 窗口恢复失败时不覆盖 with 体原始异常。
- CLI `--dry-run` 不自动 park；`cli_default_offscreen=true` 不自动 park
  `send`/`reply`；显式 `--offscreen` 保留。

验证结果：

```text
py_compile: passed
test_core.py: 84 passed in 1.16s
full pytest: 101 passed, 8 skipped in 2.72s
git diff --check: passed
```

8 个 skip 仍是真实窗口 E2E：当前微信最小化/离屏（`-32000,-32000`），未执行
真实抓图/OCR。本轮未真实发送、未启动守护、未提交 Git、未删除文件。

## UIA 搜索兜底（2026-12-05）

`open_contact` 改为 UIA 搜索优先：先读主窗口 `chat_input_field` Name；不匹配时
点 UIA 搜索按钮，按同 pid、可见、标题 `Weixin`/`微信`、尺寸 200–900 × 100–600
通过 `EnumWindows` 找独立搜索弹窗；用 `ValuePattern.SetValue` 写入目标，轮询
`search_list` 中第一个 Name 精确等于目标的 `ListItem`，再用
`post_click_client_point` 点结果中心，最后等待 `chat_input_field` Name 变成目标。
搜索无结果抛 `target_mismatch`；UIA/搜索按钮/搜索弹窗不可用时才回退 OCR 侧栏。

单测覆盖（全部 mock UIA/EnumWindows，不碰真实 GUI）：

- `_find_search_window` 按 pid/可见/标题/尺寸过滤，排除主窗口和超尺寸窗口。
- 目标不在侧栏但搜索命中时 `open_contact` 成功，`via=uia_search`，
  `ValuePattern` 写入目标，点击主窗口搜索按钮和弹窗结果各一次。
- 搜索弹窗找不到时回退 `_open_contact_via_ocr`，且搜索按钮已尝试点击。
- 搜索无结果时抛 `target_mismatch`，不调用 OCR，关闭弹窗只发往弹窗 hwnd。
- 当前会话标题是群聊时在搜索前直接拒绝。
- 搜索路径不调用 `activate_wechat`/`park_offscreen`。

验证结果：

```text
py_compile: passed
test_core.py: 89 passed in 1.19s
full pytest: 106 passed, 8 skipped in 7.97s
git diff --check: passed
```

仍需真实 GUI 验证：当前微信版本的搜索按钮 Name、搜索弹窗标题/尺寸、`search_list`
层级、结果 ListItem 点击后 `chat_input_field` Name 变化，以及搜索弹窗关闭是否
干净。本轮未真实发送、未启动守护、未提交 Git、未删除文件。

### 搜索焦点归还（2026-12-05）

真实 GUI 发现：UIA 搜索打开 `'K` 后，焦点会留在微信主窗口（主窗口 hwnd
198708）。搜索弹窗激活是微信自身行为，不能完全阻止，因此只保证最终归还且不抢
用户后切的新窗口。

- 新增 `_restore_foreground_if_wechat`：先读当前前台；当前等于 previous 直接
  True；当前前台进程不是微信进程时直接 True 且绝不抢回；只有当前仍属于微信进程
  时才 `restore_user_foreground(previous, current)`；previous 为 0 且当前微信时
  返回 False。
- `_open_contact_via_search` 进入时记录 `foreground_before`，finally 先关闭搜索
  弹窗再调用上述 helper；成功结果补 `foreground_before`/`foreground_restored`，
  失败路径也在 finally 归还。
- `open_contact` 的 `already_active` 路径不调用恢复；`send text` 外层 finally
  使用同一 helper 再兜底一次。

单测覆盖：搜索成功后归还前台；搜索抛 `TargetMismatch` 后仍归还；搜索期间用户切到
第三个进程窗口时不抢回；`previous=0` 且当前微信返回 False。

验证结果：

```text
py_compile: passed
test_core.py: 91 passed in 1.26s
full pytest: 115 passed, 1 skipped in 24.29s
git diff --check: passed
```

本次全量运行时微信窗口恰好可读，7 个 live 窗口用例实际执行并通过；仍没有真实发送。
仍需真实 GUI 采样：open_contact 前后 `GetForegroundWindow()` 是否从原窗口短暂变为
微信、再回到原窗口；以及用户中途切到第三个窗口时是否保持不动。

### AttachThreadInput 强制归还与 DB 校验后兜底（2026-12-05）

真实证据：`contacts open 'K` 和一次强制搜索文本发送中，OpenBot 原前台 723536
被 Windows 前台锁拒绝，stderr 报“焦点还原失败”；默认文本 #10 则在 backend
自报已归还后出现 DB 校验期间微信前台 1.086s。

- 新增 `_force_foreground`：按测试官探针做法读取 current/target/my 三个线程，
  对 current/target 线程 `AttachThreadInput`，`SetWindowPos(target, 0,0,0,0,0,
  SWP_NOSIZE|SWP_NOMOVE|SWP_NOACTIVATE)`、`BringWindowToTop`、`SetForegroundWindow`，
  sleep 0.1s，finally 逐个解除 AttachThreadInput；不调用 `SetCursorPos`。
- `_restore_user_foreground` 和 `_restore_foreground_if_wechat` 改为调用
  `_force_foreground`，保留“当前前台不是微信进程就不抢回”的竞态保护。
- backend 文本后台结果补 `hwnd`；文件/图片前台结果也补 `hwnd`。
- `core/send.py` 在 `_db_verify` 后调用公开的
  `backend.restore_foreground_if_wechat(previous, hwnd)`，写入
  `foreground_restored_after_verify` 并更新最终 `foreground_restored`。

单测覆盖：`_force_foreground` 的 AttachThreadInput/SetWindowPos/
BringWindowToTop/SetForegroundWindow 调用；OpenBot previous=723536 时返回 True；
用户切到第三窗口时不调用；`send_text` 在 DB verify 后再次 restore 并合并结果。

验证结果：`py_compile` 通过；`test_core.py` 94 passed；全量 pytest
`111 passed, 8 skipped in 3.56s`；`git diff --check` 通过。8 个 skip 是真实窗口
E2E，本次运行时微信窗口不可读。未真实发送、未启动守护、未提交 Git、未删除文件。

仍需真实 GUI 复测：`contacts open` 成功后 OpenBot 前台是否稳定恢复；默认文本
DB 校验完成后是否仍由微信抢占；用户中途切到第三窗口时是否完全不抢回。

### Known limitations

- OCR depends on window width; keep WeChat at roughly 1100x750 or larger.
- The red-badge heuristic can miss muted chats or chats scrolled out of view.
- Group detection remains heuristic; the CLI's whitelist + exact-title gate is
  the primary protection.
- `--json` usage errors use exit code 64, not 2, so they are not confused with
  `target_mismatch`.
