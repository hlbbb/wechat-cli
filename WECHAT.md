# WECHAT.md — 微信 AI 自动回复 CLI 契约

目标软件：`C:\Users\Zyz\Documents\微信自动回复`（WeChat-AI-AutoReply v1.2.1）

## 1. 后端分析

这是一个“**Windows 桌面自动化**”软件，不是协议客户端。CLI 必须复用它的真实实现，
不能自己重写 OCR 或发送逻辑。

| 能力 | 真实实现位置 | 说明 |
| --- | --- | --- |
| 窗口发现 | `wechat_ai_bot_dev.py:478 get_wechat_hwnd()` | 匹配 `Qt51514QWindowIcon` / `WeChatMainWndForPC`，返回 `(hwnd, ver)` |
| 离屏抓图 | `wechat_ai_bot_dev.py:511 grab_wechat_window()` | `PrintWindow` + `GetDIBits`，返回 `(PIL.Image, RECT, dpi_scale)` |
| 布局校准 | `wechat_ai_bot_dev.py:383 compute_wechat_layout()` | 基于分割线检测，输出 `sidebar_w/chat_start_x/header_h/input_h` |
| ROI 裁切 | `wechat_ai_bot_dev.py:410 get_wechat_roi_boxes()` + `:443 ocr_crop_roi()` | OCR 框回投整窗坐标 |
| 顶栏标题 | `wechat_ai_bot_dev.py:795 extract_active_chat_title()` | 当前会话名 |
| 气泡解析 | `wechat_ai_bot_dev.py:826 parse_chat_bubbles_chromatic()` | 绿底=我方，左侧非绿底=对方 |
| 未读提取 | `wechat_ai_bot_dev.py:891 extract_pending_incoming_messages()` | 最后一条我方气泡之后的对方消息 |
| 群聊/名单 | `wechat_ai_bot_dev.py:689/706` | 启发式，**存在越配风险** |
| 发送 | `wechat_ai_bot_dev.py:1131 send_reply_instant()` | 剪贴板 + Win32 击键 + 绿底差分验收 |
| 切换会话 | `wechat_ai_bot_dev.py:657 post_click_client_point()` | 0 物理鼠标移动 |
| AI 生成 | `wechat_ai_bot_dev.py:932 generate_ai_reply()` | OpenAI 兼容协议 |
| 知识库 | `knowledge_base.py:344 KnowledgeBaseManager` | 直通 / BM25 双模式 |
| 多模态 | `media_vision.py:151/349` | 图片裁剪、语音转文字 |
| 守护进程 | `wechat_ai_bot_dev.py:1633 main_loop()` | PID 文件 + 日志 |

配置：`wechat_config_dev.json`（与原始程序共用同一份，路径可由 `--home` 覆盖）。

## 2. 目录契约

```text
agent-harness/
├── WECHAT.md
├── setup.py
└── cli_anything/
    └── wechat/
        ├── __init__.py          # __version__
        ├── __main__.py
        ├── wechat_cli.py        # Click 入口 + REPL
        ├── README.md
        ├── core/
        │   ├── app.py           # status / capture / doctor
        │   ├── state.py         # snapshot / layout / active
        │   ├── contacts.py      # list / open
        │   ├── messages.py      # list / pending
        │   ├── send.py          # send text
        │   ├── reply.py         # draft / auto
        │   ├── kb.py            # list / add / search / remove
        │   ├── daemon.py        # start / stop / status / logs
        │   ├── config.py        # show / get / set / path
        │   └── session.py       # 会话状态 + 锁定写入
        ├── utils/
        │   ├── wechat_backend.py  # 唯一允许 import 原始程序的地方
        │   └── repl_skin.py
        ├── skills/SKILL.md
        └── tests/
            ├── TEST.md
            ├── test_core.py
            └── test_full_e2e.py
```

`cli_anything/` 目录本身**不能**有 `__init__.py`（PEP 420 命名空间包）。

## 3. 输出契约

所有命令支持 `--json`。JSON 一律输出单行对象：

```json
{"ok": true, "command": "state.snapshot", "data": {...}, "meta": {"elapsed_ms": 812.4}}
```

失败：

```json
{"ok": false, "command": "send.text", "error": "target_mismatch", "message": "...", "exit_code": 2}
```

`error` 取值固定：`wechat_not_found`、`wechat_not_readable`、`target_mismatch`、
`config_missing`、`config_invalid`、`api_error`、`send_failed`、`unsupported`、`not_ready`、
`background_unavailable`、`db_unavailable`、`db_error`、`usage_error`、`internal_error`。
用法错误 exit 64，避免与安全拒绝的 exit 2 混淆。

窗口被最小化或停在离屏坐标时，读命令返回 `wechat_not_readable`（exit 3），
提示先运行 `app restore`；不会返回空数据冒充成功。

## 4. 命令面

### app

| 命令 | 说明 |
| --- | --- |
| `app status` | 是否安装/运行、hwnd、版本、窗口矩形、`readable`（最小化/离屏时为 false） |
| `app restore` | 把最小化或离屏的微信窗口恢复到可 OCR 的尺寸与位置，并把前台焦点还给调用前的窗口 |
| `app offscreen` | 把微信停到 `-3000,-3000`，不占桌面；OCR/发送仍可用 |
| `app onscreen` | 把离屏微信恢复到保存的桌面位置 |
| `app capture -o PATH` | 抓一张窗口图落盘，返回 `path/width/height/sha256` |
| `app doctor` | 逐项自检：窗口、抓图、布局、OCR、配置、API Key、知识库；`ok` 只表示核心诊断通过，不授予发送权限；`ready_for_send` 还要求 API Key，`ready_for_reply` 还要求知识库可用；核心检查失败时 exit 3，缺 Key 时仍 exit 0 但两个 ready 字段为 false |

### state

| 命令 | 说明 |
| --- | --- |
| `state snapshot` | 当前会话名、布局、气泡数、未读条数、窗口尺寸、`no_active_chat`、`ocr_warning` |
| `state layout` | 仅返回布局数值 |
| `state active` | 当前会话名 + 是否命中白名单 |

### contacts / messages

| 命令 | 说明 |
| --- | --- |
| `contacts list` | 侧栏会话列表（名字、y 坐标、是否有红点） |
| `contacts open NAME` | 优先 UIA 搜索定位联系人，失败才回退 OCR 侧栏；切换后复核 `chat_input_field`/顶栏 |
| `messages list --limit N` | 最近 N 条气泡（`role: me|them`、text、y） |
| `messages pending` | 只返回待回复的对方消息 |

### send / reply

| 命令 | 说明 |
| --- | --- |
| `send text -t NAME --text TEXT` | 发送前严格校验顶栏 == NAME，再发送并做绿底验收 |
| `send text -t NAME --text TEXT --dry-run` | 只做校验，返回 `would_send` |
| `send file -t NAME --path FILE` | CF_HDROP 粘贴文件，Enter 发送，轮询本地库确认文件消息 |
| `send image -t NAME --path IMG [--path ...]` | 同上，支持多张图片；按 `kind=image` 或文件名命中且 `file_ext` 为图片扩展名的 `kind=file` 验证 |
| `--allow-non-whitelist` | 显式允许白名单外的一次性发送；群聊/黑名单仍拒绝 |
| `--foreground` | 文本仅允许后台失败后回退，不强制前台；文件/图片真实发送必须显式传入 |
| `reply draft -t NAME [--text TEXT] [--allow-non-whitelist]` | 只调 AI 生成草稿，不发送 |
| `reply auto -t NAME [--allow-non-whitelist]` | 读未读 → AI 生成 → 发送，一条命令完成 |

### kb / daemon / config

| 命令 | 说明 |
| --- | --- |
| `kb list` / `kb add PATH` / `kb search QUERY` | 知识库管理 |
| `kb remove DOC_ID` | 删除文档，**必须走回收站**，否则拒绝 |
| `daemon start/stop/status/logs` | 复用 PID 文件与日志 |
| `config path/show/get/set/init` | 读写 `wechat_config_dev.json`；`init` 从模板生成安全初始配置 |
| `db accounts/sessions/messages/media/contacts/group-members/doctor` | 只读本地 SQLCipher 数据库；历史消息、精确时间、群成员、原图/原文件 |

`db doctor` 在数据目录、密钥或 `wchat-core-min` 不可用时返回
`db_unavailable`（exit 4），不会把空结果当成成功。

窗口类命令默认**不移动微信**，用户可以把微信放在桌面正常对话；
需要后台运行时显式传 `--offscreen` 停到 `-3000,-3000`，需要看微信时用
`--restore` 或 `app onscreen`。`config init --force` 会先把旧配置改名为
`wechat_config_dev.json.bak-<timestamp>`，不会静默覆盖。

默认发送路径**不移动、不停靠、不激活**微信：`send text` 使用 UIA +
PostMessage 后台写入；发送前后记录 `GetForegroundWindow()`，若微信抢到前台会
立即把焦点还给原窗口，并在结果中返回 `foreground_restored`。归还前会再读一次
当前前台：若用户已经切到别的窗口，就不再抢回。UIA 基础设施失败（未安装或找不到
控件）直接失败，不会为了“修标题”去切会话；只有控件存在但标题不匹配时才
`open_contact`。后台文本失败时 CLI 直接返回 `background_unavailable`，不会自动
抢焦点或移动鼠标；`send text --foreground` 只是允许失败后回退到前台路径，不强制
前台。文件/图片真实发送仍依赖前台剪贴板粘贴，必须显式传 `--foreground`，发送
结束同样归还原前台。
`temporary_offscreen()` 作为显式离屏兼容 API 保留，进入时记录前台窗口，退出
恢复窗口状态和原前台；显式 `--offscreen` 使用的 `park_offscreen()` 也会在移动
窗口后归还原前台。`--dry-run` 不改窗口；`cli_default_offscreen=true` 也不会再
自动给 `send`/`reply` 停靠窗口，只有显式 `--offscreen` 会停靠。

`capture()` 对 PrintWindow 空图/全黑图做 3 次短重试（每次间隔 0.1s），降低瞬时
`wechat_not_found`；三次仍空或仍黑时明确返回未捕获，不会假装发送成功。

本地库回执验证只接受自己发出的消息：`sender == "我"`，或
`sender_username == payload["account"]`；对方发来同文本/同名图片不会被当成发送
成功。

### 联系人切换：UIA 搜索优先

`contacts open` 和发送前的 `open_contact` 不再依赖截图/OCR 侧栏。流程是：

1. 用 `_uia_input_control` 读主窗口 `chat_input_field` 的 Name；已等于目标直接
   返回 `already_active`。
2. 不匹配时点主窗口 UIA 搜索按钮（Name=`搜索`），用 Win32 `EnumWindows` 按
   同 pid、可见、标题 `Weixin`/`微信`、尺寸约 200–900 × 100–600 找独立搜索弹窗。
3. 用弹窗内 Edit（Name=`搜索`）的 `ValuePattern.SetValue(target)` 写入目标，
   轮询 List（AutomationId=`search_list`）子项；第一个 Name 精确等于目标的
   `ListItem` 才是联系人。
4. 对该 ListItem 用 `post_click_client_point` 点矩形中心（UIA Invoke 不会打开会话），
   再等待主窗口 `chat_input_field` Name 变成目标。
5. 搜索失败时关闭搜索弹窗（Escape/WM_CLOSE，仅作用于弹窗 hwnd）；搜索无结果抛
   `target_mismatch`。只有 UIA 基础设施不可用、搜索按钮找不到或搜索弹窗未出现时，
   才回退到现有 OCR 侧栏路径。

搜索路径本身不调用 `activate_wechat`、不 `park_offscreen`、不移动窗口，只用
UIA ValuePattern + PostMessage 点击；但搜索弹窗是微信自身创建的，可能短暂把微信
带到前台，无法完全阻止。`open_contact` 会在 finally 关闭弹窗后按进程判断当前
前台：只有当前前台仍属于微信进程时才把焦点还给调用前窗口；如果用户已经切到其他
进程，绝不抢回。`send text` 外层 finally 也会再做一次同样的兜底。该路径依赖当前
微信 4.x 的 UIA 结构；版本升级后需要重新确认搜索按钮、弹窗标题/尺寸、
`search_list` 和结果 ListItem 的层级。

前台归还在必要时使用 `_force_foreground(module, hwnd)`：读取当前前台线程、目标
线程和当前线程，分别 `AttachThreadInput`，随后 `SetWindowPos(SWP_NOSIZE|
SWP_NOMOVE|SWP_NOACTIVATE)`、`BringWindowToTop`、`SetForegroundWindow`，最后逐个
解除 AttachThreadInput。它不调用 `SetCursorPos`，不移动鼠标。两个焦点恢复 helper
都只在确认当前前台仍属于微信进程时调用它；用户切到第三个进程窗口时绝不抢回。

`send text` 在本地数据库校验完成后还有第二次焦点兜底：backend 结果带 `hwnd` 和
`foreground_before`，`core/send.py` 调用公开的
`backend.restore_foreground_if_wechat(previous, hwnd)`，把结果写为
`foreground_restored_after_verify`，并更新最终 `foreground_restored`。这样 DB 校验
期间微信再次抢到前台也会被归还。

## 读取路径选择

| 需求 | 路径 | 说明 |
| --- | --- | --- |
| 当前窗口、未读一眼 | `state snapshot` / `messages pending` | 屏幕 OCR，约 5–7s，只能看可见区域 |
| 历史、精确时间、群发送者 | `db messages` | 本地库解密，约 0.1–0.3s |
| 原图/原文件 | `db media` | 从本地库导出原件；微信已清理的附件标记 `missing` |
| 发送 | `send text` / `reply auto` | 仍是屏幕 + Win32 自动化，读库不能发送 |

`db` 通过 `wchat-core-min` 的 `python -m wchat_core` 执行，数据目录解析顺序：
`--data-dir` → `WCHAT_DATA_DIR` → 配置项 `wchat_data_dir` → 常见本地路径。

## 5. 安全规则（硬性）

1. **严格目标校验**：`normalize(text)` 后必须**完全相等**才算命中。
   禁止复用 `is_name_matched_strict()` 的前缀/截断容错，避免 `张三` 命中 `张三丰`。
2. **群聊拒绝**：`send`/`reply auto` 的目标若被判定为群聊，直接 `exit 2`。
3. **写前二次确认**：发送前重新抓图并 OCR 顶栏，顶栏不符则中止。
4. **默认白名单**：`reply auto` / `reply draft` 在 `whitelist_mode=true` 时要求目标在
   `whitelist` 内；可用 `--allow-non-whitelist` 一次性放行，群聊/黑名单仍拒绝。
5. **删除走回收站**：任何删除必须 `send2trash`；库不可用时返回错误，不静默删除。
6. **不改上游文件**：`wechat_ai_bot_dev.py` 等保持只读引用。
7. **输入框草稿硬校验**：发送前点击输入框，执行 Ctrl+A/Ctrl+C 读取选区；
   若剪贴板出现非空草稿则中止发送，避免 `i1ke正式测试...` 这类拼接污染。

## 6. 测试要求

- `test_core.py`：纯函数与适配层，使用合成图像/假数据，不依赖真实微信。
- `test_full_e2e.py`：真实窗口抓图、布局、OCR、`state snapshot`；
  `send` 只允许 `--dry-run` 或对可控目标执行，**禁止向真实好友发送测试消息**。
- `TEST.md` 先写计划，跑完追加真实结果（含耗时与产物路径）。
- 子进程测试必须走 `_resolve_cli("cli-anything-wechat")`。
