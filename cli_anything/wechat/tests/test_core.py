"""Unit tests for the WeChat harness safety layer and core adapters."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from cli_anything.wechat.core import app, config, db, kb, messages, reply, send
from cli_anything.wechat.utils import wechat_backend as backend


PROJECT_ROOT = Path(__file__).resolve().parents[4]


def _cfg(**overrides):
    data = {
        "whitelist_mode": True,
        "whitelist": ["好友备注A", "Alice"],
        "blacklist": ["微信团队", "文件传输助手"],
    }
    data.update(overrides)
    return data


class _FakeImage:
    def __init__(self, width: int = 1100, height: int = 750):
        self.size = (width, height)


def test_norm_strict_normalizes_width_and_punctuation():
    assert backend.norm_strict(" Ａlice ") == "alice"
    assert backend.norm_strict("好友·备注A") == "好友·备注a"
    assert backend.norm_strict("·张三·") == "张三"
    assert backend.norm_strict("\u200b张三") == "张三"


def test_norm_strict_none_and_blank():
    assert backend.norm_strict(None) == ""
    assert backend.norm_strict(" \u3000 ") == ""


def test_names_equal_exact_only():
    assert backend.names_equal("张三", " 张 三 ") is True
    assert backend.names_equal("张三", "张三丰") is False
    assert backend.names_equal("张三丰", "张三") is False


def test_names_equal_rejects_empty():
    assert backend.names_equal("", "") is False
    assert backend.names_equal("Alice", "") is False


def test_verify_target_requires_full_equality():
    assert backend.verify_target("张三", "张三") is True
    assert backend.verify_target("张 三", "张三") is True
    assert backend.verify_target("张三 在线", "张三") is False
    assert backend.verify_target("张三丰", "张三") is False
    assert backend.verify_target("张三 丰", "张三") is False
    assert backend.verify_target("家庭 (25)", "家庭") is False
    assert backend.verify_target("", "张三") is False


def test_verify_target_rejects_substring():
    assert backend.verify_target("我是张三丰", "张三") is False
    assert backend.verify_target("张三的好友", "张三") is False


def test_assert_sendable_accepts_whitelisted(monkeypatch):
    monkeypatch.setattr(backend, "is_group_strict", lambda name: False)
    backend.assert_sendable("好友备注A", _cfg())


def test_assert_sendable_rejects_group(monkeypatch):
    monkeypatch.setattr(backend, "is_group_strict", lambda name: True)
    with pytest.raises(backend.TargetMismatch, match="group"):
        backend.assert_sendable("好友备注A", _cfg())


def test_assert_sendable_rejects_blacklist(monkeypatch):
    monkeypatch.setattr(backend, "is_group_strict", lambda name: False)
    with pytest.raises(backend.TargetMismatch, match="blacklisted"):
        backend.assert_sendable("微信团队", _cfg(whitelist=["微信团队"]))


def test_assert_sendable_rejects_non_whitelist(monkeypatch):
    monkeypatch.setattr(backend, "is_group_strict", lambda name: False)
    with pytest.raises(backend.TargetMismatch, match="whitelist"):
        backend.assert_sendable("陌生人", _cfg())


def test_assert_sendable_rejects_empty_target(monkeypatch):
    monkeypatch.setattr(backend, "is_group_strict", lambda name: False)
    with pytest.raises(backend.TargetMismatch, match="empty"):
        backend.assert_sendable("  ", _cfg())


def test_assert_sendable_allows_non_whitelist_when_disabled(monkeypatch):
    monkeypatch.setattr(backend, "is_group_strict", lambda name: False)
    backend.assert_sendable("陌生人", _cfg(whitelist_mode=False))


def test_assert_openable_allows_non_whitelist(monkeypatch):
    monkeypatch.setattr(backend, "is_group_strict", lambda name: False)
    backend.assert_openable("陌生人", _cfg())


def test_assert_openable_rejects_group(monkeypatch):
    monkeypatch.setattr(backend, "is_group_strict", lambda name: True)
    with pytest.raises(backend.TargetMismatch, match="group"):
        backend.assert_openable("家庭", _cfg())


@pytest.mark.parametrize(
    "text",
    ["", "   ", "12:30", "昨天23:28", "2026-12-05", "查看更多消息", "发送"],
)
def test_is_chrome_text_filters_timestamps_and_system_rows(text):
    assert backend._is_chrome_text(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "在吗",
        "收到，谢谢",
        "明早10点见",
        "12345",
        "昨天那事你考虑得怎么样",
        "12:30 开会",
        "星期天有空吗",
        "语音输入法坏了",
    ],
)
def test_is_chrome_text_keeps_real_messages(text):
    assert backend._is_chrome_text(text) is False


def test_config_dotted_path_read(tmp_path, monkeypatch):
    path = tmp_path / "wechat_config_dev.json"
    path.write_text(
        json.dumps({"openai_api": {"model": "m1"}, "whitelist": ["A"]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(backend, "config_path", lambda: path)
    assert config.get_value("openai_api.model") == {"key": "openai_api.model", "value": "m1"}
    assert config.get_value("whitelist")["value"] == ["A"]


def test_config_dotted_path_missing(tmp_path, monkeypatch):
    path = tmp_path / "wechat_config_dev.json"
    path.write_text(json.dumps({"openai_api": {}}), encoding="utf-8")
    monkeypatch.setattr(backend, "config_path", lambda: path)
    with pytest.raises(backend.ConfigMissing) as exc_info:
        config.get_value("openai_api.model")
    assert exc_info.value.code == "config_missing"
    assert exc_info.value.exit_code == 4


def test_config_set_parses_json_and_writes(tmp_path, monkeypatch):
    path = tmp_path / "wechat_config_dev.json"
    path.write_text(json.dumps({"openai_api": {"temperature": 0.7}}), encoding="utf-8")
    monkeypatch.setattr(backend, "config_path", lambda: path)
    result = config.set_value("openai_api.temperature", "0.2")
    assert result["value"] == 0.2
    assert json.loads(path.read_text(encoding="utf-8"))["openai_api"]["temperature"] == 0.2


def test_config_set_rejects_empty_segment(tmp_path, monkeypatch):
    path = tmp_path / "wechat_config_dev.json"
    path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(backend, "config_path", lambda: path)
    with pytest.raises(backend.ConfigInvalid) as exc_info:
        config.set_value("openai_api..model", "x")
    assert exc_info.value.code == "config_invalid"
    assert exc_info.value.exit_code == 4


def test_config_show_redacts_api_key(tmp_path, monkeypatch):
    path = tmp_path / "wechat_config_dev.json"
    path.write_text(
        json.dumps({"openai_api": {"api_key": "sk-secret"}, "api_key": "sk-top"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(backend, "config_path", lambda: path)
    data = config.show()
    assert data["openai_api"]["api_key"] == "[REDACTED]"
    assert data["api_key"] == "[REDACTED]"


def test_config_path_reports_existence(tmp_path, monkeypatch):
    path = tmp_path / "wechat_config_dev.json"
    path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(backend, "config_path", lambda: path)
    assert config.path() == {"path": str(path), "exists": True}


def test_app_status_does_not_capture(monkeypatch):
    """A minimized window must still produce a status payload."""
    monkeypatch.setattr(backend, "require_window", lambda: 123)
    monkeypatch.setattr(
        backend,
        "window_state",
        lambda hwnd: {
            "hwnd": hwnd,
            "visible": True,
            "minimized": True,
            "offscreen": True,
            "width": 199,
            "height": 34,
            "left": -32000,
            "top": -32000,
            "readable": False,
        },
    )
    monkeypatch.setattr(backend, "daemon_status", lambda: {"running": False, "pid": None})
    monkeypatch.setattr(backend, "load_config", lambda: _cfg())
    monkeypatch.setattr(backend, "config_has_key", lambda cfg: False)
    monkeypatch.setattr(backend, "config_path", lambda: Path("cfg.json"))
    monkeypatch.setattr(
        backend,
        "capture",
        lambda *args, **kwargs: pytest.fail("status must not capture"),
    )
    data = app.status()
    assert data["readable"] is False
    assert data["window"]["minimized"] is True


def test_default_offscreen_config(monkeypatch):
    monkeypatch.setattr(backend, "load_config", lambda: {"cli_default_offscreen": False})
    assert backend.default_offscreen() is False
    monkeypatch.setattr(backend, "load_config", lambda: {"other": 1})
    assert backend.default_offscreen() is False

    def missing():
        raise backend.ConfigMissing("missing")

    monkeypatch.setattr(backend, "load_config", missing)
    assert backend.default_offscreen() is False


def test_redact_payload_masks_nested_key():
    from cli_anything.wechat import wechat_cli

    masked = wechat_cli._redact_payload(
        {"key": "openai_api.api_key", "value": "sk-secret", "nested": {"token": "abc"}}
    )
    assert masked["value"] == "[REDACTED]"
    assert masked["nested"]["token"] == "[REDACTED]"


def test_send_dry_run_does_not_send(monkeypatch):
    calls = []

    def fake_send(target, text, *, dry_run=False, cfg=None, allow_non_whitelist=False):
        calls.append((target, text, dry_run))
        return {"dry_run": True, "would_send": text, "active_title": target}

    monkeypatch.setattr(backend, "send_text", fake_send)
    result = send.send_text("好友备注A", "你好", dry_run=True)
    assert result["dry_run"] is True
    assert calls == [("好友备注A", "你好", True)]


def test_send_result_marks_target_matched(monkeypatch):
    monkeypatch.setattr(
        backend,
        "send_text",
        lambda target, text, dry_run=False, **kwargs: {
            "sent": True,
            "verified": True,
            "target": target,
        },
    )
    assert send.send_text("好友备注A", "你好")["target_matched"] is True


def test_send_preview_always_dry_run(monkeypatch):
    seen = {}

    def fake_send(target, text, *, dry_run=False, cfg=None, allow_non_whitelist=False):
        seen["dry_run"] = dry_run
        return {"dry_run": True, "would_send": text}

    monkeypatch.setattr(backend, "send_text", fake_send)
    send.preview_text("好友备注A", "预览")
    assert seen["dry_run"] is True


def test_file_drop_bytes_contains_utf16_path(tmp_path):
    path = tmp_path / "图片.png"
    payload = backend._file_drop_bytes([path])
    assert int.from_bytes(payload[:4], "little") == 20
    assert str(path.resolve()).encode("utf-16-le") in payload


def test_send_file_verifies_via_db(monkeypatch, tmp_path):
    source = tmp_path / "report.xlsm"
    source.write_bytes(b"x")
    monkeypatch.setattr(
        backend,
        "send_file",
        lambda target, path, **kwargs: {
            "sent": True,
            "verified": None,
            "started_at": int(time.time()),
            "target": target,
            "files": [str(path)],
        },
    )
    monkeypatch.setattr(
        db,
        "messages",
        lambda target, **kwargs: {
            "messages": [
                {
                    "kind": "file",
                    "text": "report.xlsm",
                    "timestamp": int(time.time()),
                    "local_id": 1,
                    "time": "now",
                    "sender": "我",
                }
            ]
        },
    )
    result = send.send_file("好友备注A", source)
    assert result["sent"] is True
    assert result["verified"] is True
    assert result["verification"] == "db_message"


def test_send_image_verifies_expected_count(monkeypatch, tmp_path):
    paths = [tmp_path / "a.png", tmp_path / "b.jpg"]
    for path in paths:
        path.write_bytes(b"x")
    monkeypatch.setattr(
        backend,
        "send_image",
        lambda target, images, **kwargs: {
            "sent": True,
            "verified": None,
            "started_at": int(time.time()),
            "target": target,
            "files": [str(p) for p in images],
        },
    )
    monkeypatch.setattr(
        db,
        "messages",
        lambda target, **kwargs: {
            "messages": [
                {"kind": "image", "text": "[图片]", "timestamp": int(time.time()), "local_id": 1},
                {"kind": "image", "text": "[图片]", "timestamp": int(time.time()), "local_id": 2},
            ]
        },
    )
    result = send.send_image("好友备注A", paths)
    assert result["verified"] is True
    assert len(result["matched_messages"]) == 2


def test_reply_draft_with_text_never_sends(monkeypatch):
    monkeypatch.setattr(backend, "assert_sendable", lambda target, cfg: None)
    monkeypatch.setattr(backend, "load_config", lambda: _cfg())
    monkeypatch.setattr(
        backend,
        "generate_reply",
        lambda sender, message: {"reply": f"re:{message}", "elapsed_ms": 1.0},
    )
    monkeypatch.setattr(
        backend,
        "send_text",
        lambda *args, **kwargs: pytest.fail("draft must not send"),
    )
    result = reply.draft("好友备注A", text="在吗")
    assert result["draft"] == "re:在吗"
    assert result["sent"] is False


def test_reply_draft_empty_pending_raises(monkeypatch):
    monkeypatch.setattr(backend, "assert_sendable", lambda target, cfg: None)
    monkeypatch.setattr(backend, "load_config", lambda: _cfg())
    monkeypatch.setattr(backend, "open_contact", lambda target: {"active_title": target})
    monkeypatch.setattr(
        backend,
        "snapshot",
        lambda: {"active_title": "好友备注A", "pending": {"combined": ""}},
    )
    with pytest.raises(ValueError, match="pending"):
        reply.draft("好友备注A")


def test_reply_auto_dry_run_does_not_send(monkeypatch):
    monkeypatch.setattr(backend, "assert_sendable", lambda target, cfg: None)
    monkeypatch.setattr(backend, "load_config", lambda: _cfg())
    monkeypatch.setattr(backend, "open_contact", lambda target: {"active_title": target})
    monkeypatch.setattr(
        backend,
        "snapshot",
        lambda: {"active_title": "好友备注A", "pending": {"combined": "在吗"}},
    )
    monkeypatch.setattr(
        backend,
        "generate_reply",
        lambda sender, message: {"reply": "在的", "elapsed_ms": 1.0},
    )
    monkeypatch.setattr(
        backend,
        "send_text",
        lambda *args, **kwargs: pytest.fail("dry-run must not send"),
    )
    result = reply.auto("好友备注A", dry_run=True)
    assert result["dry_run"] is True
    assert result["draft"] == "在的"


def test_reply_auto_sends_and_verifies(monkeypatch):
    monkeypatch.setattr(backend, "assert_sendable", lambda target, cfg: None)
    monkeypatch.setattr(backend, "load_config", lambda: _cfg())
    monkeypatch.setattr(backend, "open_contact", lambda target: {"active_title": target})
    monkeypatch.setattr(
        backend,
        "snapshot",
        lambda: {"active_title": "好友备注A", "pending": {"combined": "在吗"}},
    )
    monkeypatch.setattr(
        backend,
        "generate_reply",
        lambda sender, message: {"reply": "在的", "elapsed_ms": 1.0},
    )
    monkeypatch.setattr(
        backend,
        "send_text",
        lambda target, text, **kwargs: {"sent": True, "verified": True},
    )
    result = reply.auto("好友备注A")
    assert result["sent"] is True
    assert result["verified"] is True


def test_reply_auto_rejects_cross_conversation_context(monkeypatch):
    """Pending must come from the target chat, never the previously active one."""
    monkeypatch.setattr(backend, "assert_sendable", lambda target, cfg: None)
    monkeypatch.setattr(backend, "load_config", lambda: _cfg())
    monkeypatch.setattr(backend, "open_contact", lambda target: {"active_title": target})
    monkeypatch.setattr(
        backend,
        "snapshot",
        lambda: {"active_title": "好友备注B", "pending": {"combined": "李四的消息"}},
    )
    monkeypatch.setattr(
        backend,
        "generate_reply",
        lambda *args, **kwargs: pytest.fail("must not generate from the wrong chat"),
    )
    with pytest.raises(backend.TargetMismatch, match="not '好友备注A'"):
        reply.auto("好友备注A")


def test_kb_list_wraps_count(monkeypatch):
    monkeypatch.setattr(backend, "kb_list", lambda: [{"id": "d1", "name": "doc"}])
    assert kb.list_documents() == {"count": 1, "documents": [{"id": "d1", "name": "doc"}]}


def test_kb_remove_delegates_to_backend(monkeypatch):
    seen = []
    monkeypatch.setattr(backend, "kb_remove", lambda doc_id: seen.append(doc_id) or {"removed": doc_id})
    assert kb.remove("d1") == {"removed": "d1"}
    assert seen == ["d1"]


def test_messages_list_orders_and_limits(monkeypatch):
    monkeypatch.setattr(
        backend,
        "snapshot",
        lambda: {
            "bubbles": [
                {"role": "them", "text": "b", "first_y": 200},
                {"role": "me", "text": "a", "first_y": 100},
                {"role": "them", "text": "c", "first_y": 300},
            ]
        },
    )
    result = messages.list_messages(limit=2)
    assert [item["text"] for item in result["messages"]] == ["b", "c"]
    assert result["count"] == 2


def test_messages_pending_includes_active_title(monkeypatch):
    monkeypatch.setattr(
        backend,
        "snapshot",
        lambda: {"active_title": "好友备注A", "pending": {"count": 1, "combined": "在吗"}},
    )
    result = messages.pending_messages()
    assert result["active_title"] == "好友备注A"
    assert result["combined"] == "在吗"


def test_doctor_ok_is_not_a_send_or_reply_gate(monkeypatch):
    monkeypatch.setattr(backend, "upstream_home", lambda: PROJECT_ROOT)
    monkeypatch.setattr(backend, "require_window", lambda: 123)
    monkeypatch.setattr(
        backend,
        "window_state",
        lambda hwnd: {"readable": True, "width": 1100, "height": 750},
    )
    img = _FakeImage()
    monkeypatch.setattr(backend, "capture", lambda hwnd: (img, type("Info", (), {"width": 1100, "height": 750})()))
    monkeypatch.setattr(
        backend,
        "layout_of",
        lambda image: {
            "sidebar_w": 83,
            "chat_start_x": 284,
            "header_h": 100,
            "input_h": 140,
        },
    )
    monkeypatch.setattr(backend, "active_title", lambda image, layout: "好友备注A")
    monkeypatch.setattr(
        backend,
        "load_config",
        lambda: {"whitelist": ["好友备注A"], "openai_api": {"api_key": ""}},
    )
    monkeypatch.setattr(backend, "config_path", lambda: Path("wechat_config_dev.json"))
    monkeypatch.setattr(backend, "config_has_key", lambda cfg: False)
    monkeypatch.setattr(backend, "kb_list", lambda: [])

    data = backend.doctor()
    assert data["ok"] is True
    assert data["ready_for_send"] is False
    assert data["ready_for_reply"] is False
    assert data["gates"]["ready_for_send"].startswith("Requires core diagnostics")
