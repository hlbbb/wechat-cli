# cli-anything-wechat

面向 Windows 微信桌面端的 agent-native CLI harness。它不重写微信客户端，而是在现有
WeChat-AI-AutoReply v1.2.1 的窗口捕获、OCR 和本地数据库能力之上，提供稳定的命令面、
`--json` 输出和可审计的发送校验。

## 功能

- `contacts` / `state` / `messages`：查看会话、当前聊天、最近气泡和待回复消息
- `send text`：严格目标校验后后台发送文本，并用本地数据库复核
- `send image/file`：显式 `--foreground` 才发送附件，发送后数据库复核
- `db`：读取微信 4.x 本地数据库历史、联系人和附件
- `reply`：生成 AI 回复草稿，可选择发送
- `config` / `daemon` / `kb` / `app`：配置、守护进程、知识库和窗口诊断

## 环境要求

- Windows 10/11
- 微信 4.x 桌面版
- Python 3.10+
- 上游 WeChat-AI-AutoReply v1.2.1（提供 `wechat_ai_bot_dev.py`、窗口捕获和 OCR 依赖）
- 可选的 `wchat-core-min`，用于 `db` 命令

## 安装

```powershell
cd <path-to-WeChat-AI-AutoReply>\agent-harness
& <path-to-WeChat-AI-AutoReply>\.venv\Scripts\python.exe -m pip install -e .
& <path-to-WeChat-AI-AutoReply>\.venv\Scripts\python.exe -m cli_anything.wechat --help
```

安装后的命令是 `cli-anything-wechat`，也可以使用 `python -m cli_anything.wechat`。

## 快速开始

```powershell
cli-anything-wechat --json app status
cli-anything-wechat --json contacts list
cli-anything-wechat --json send text -t "联系人" --text "你好"
cli-anything-wechat --json send image -t "联系人" --path ".\a.png" --foreground
cli-anything-wechat --json send file -t "联系人" --path ".\report.pdf" --foreground
cli-anything-wechat --json db messages --chat "联系人" --date today
```

默认只允许白名单联系人；非白名单需要显式 `--allow-non-whitelist`。附件默认拒绝，
必须显式 `--foreground`。

## 安全模型

- 文本发送优先走后台 UIA/消息路径，不移动鼠标
- 附件发送需要短暂前台焦点，结束后恢复原前台窗口
- 目标不匹配、群聊、输入框已有内容时拒绝发送
- 数据库校验失败时返回 `verified=false`，不静默成功
- 没有 `SetCursorPos`，不会主动移动物理鼠标

## 测试

```powershell
& <path-to-WeChat-AI-AutoReply>\.venv\Scripts\python.exe -m pytest cli_anything/wechat/tests -q
```

2026-12-05 快照：`118 passed, 1 skipped`。

## 文档

- [WECHAT.md](WECHAT.md)
- [CLI README](cli_anything/wechat/README.md)
- [测试说明](cli_anything/wechat/tests/TEST.md)

## 状态

早期版本，命令面和 `--json` 契约仍可能调整。真实发送前请先在测试联系人上验证。
