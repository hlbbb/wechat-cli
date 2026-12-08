"""Unit tests for the WeChat harness safety layer and core adapters."""

from __future__ import annotations

from contextlib import contextmanager
import json
import sys
import time
from pathlib import Path

from click.testing import CliRunner
from PIL import Image
import pytest

from cli_anything.wechat.core import app, config, db, kb, messages, reply, send
from cli_anything.wechat import wechat_cli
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


def _window_state(minimized=False, offscreen=False, left=100, top=100):
    return {
        "hwnd": 321,
        "visible": not minimized,
        "minimized": minimized,
        "offscreen": offscreen,
        "width": 1200,
        "height": 800,
        "left": -3000 if offscreen else left,
        "top": -3000 if offscreen else top,
        "readable": not minimized,
    }


def _patch_temporary_offscreen(monkeypatch, original_state):
    calls = []
    state = dict(original_state)
    foreground = {"hwnd": 999}

    class FakeDword:
        value = 0

    class FakeCtypes:
        @staticmethod
        def byref(obj):
            return obj

    class FakeWintypes:
        DWORD = FakeDword

    def fake_window_state(hwnd=None):
        return dict(state)

    def fake_park(hwnd=None):
        calls.append("park")
        state.update(offscreen=True, left=-3000, top=-3000)
        foreground["hwnd"] = 321
        return {"before": dict(original_state), "after": dict(state), "parked": True}

    def fake_bring_onscreen(hwnd=None, activate=True):
        calls.append(f"onscreen:activate={activate}")
        state.update(offscreen=False, minimized=False, left=100, top=100)
        return {"before": dict(state), "after": dict(state), "onscreen": True, "activated": activate}

    class FakeUser32:
        def GetForegroundWindow(self):
            return foreground["hwnd"]

        def GetWindowThreadProcessId(self, hwnd, arg):
            pid = 100 if hwnd in {999, 321, 0} else 200
            if arg is None:
                return 10 if pid == 100 else 20
            arg.value = pid
            return 1

        def AttachThreadInput(self, my_thread, tid, attach):
            return True

        def SetWindowPos(self, hwnd, after, x, y, width, height, flags):
            return True

        def BringWindowToTop(self, hwnd):
            return True

        def SetForegroundWindow(self, hwnd):
            foreground["hwnd"] = hwnd
            return True

        def ShowWindow(self, hwnd, code):
            calls.append(f"show:{code}")
            state.update(minimized=(code == 6), offscreen=False)
            return True

    class FakeModule:
        user32 = FakeUser32()
        wintypes = FakeWintypes
        ctypes = FakeCtypes

        class kernel32:
            @staticmethod
            def GetCurrentThreadId():
                return 99

    monkeypatch.setattr(backend, "window_state", fake_window_state)
    monkeypatch.setattr(backend, "require_window", lambda: 321)
    monkeypatch.setattr(backend, "park_offscreen", fake_park)
    monkeypatch.setattr(backend, "bring_onscreen", fake_bring_onscreen)
    monkeypatch.setattr(backend, "bot", lambda: FakeModule())
    return calls


class _FakeImage:
    def __init__(self, width: int = 1100, height: int = 750):
        self.size = (width, height)


class _FakeRect:
    def __init__(self, left: int, top: int, right: int, bottom: int):
        self.left = left
        self.top = top
        self.right = right
        self.bottom = bottom


class _FakeValuePattern:
    def __init__(self):
        self.value = ""

    def SetValue(self, value):
        self.value = value


class _FakeUiaControl:
    def __init__(
        self,
        name: str = "",
        *,
        control_type: str = "",
        automation_id: str = "",
        children=None,
        rect=None,
    ):
        self.Name = name
        self.ControlTypeName = control_type
        self.AutomationId = automation_id
        self._children = list(children or [])
        self.BoundingRectangle = rect or _FakeRect(0, 0, 10, 10)
        self._value_pattern = _FakeValuePattern()

    def Exists(self, *args):
        return True

    def GetChildren(self):
        return list(self._children)

    def GetValuePattern(self):
        return self._value_pattern


class _FakeUiaModule:
    def __init__(self, main_window, popup_window, search_button):
        self.main_window = main_window
        self.popup_window = popup_window
        self.search_button = search_button

    def ControlFromHandle(self, hwnd):
        if hwnd == 321:
            return self.main_window
        if hwnd == 654:
            return self.popup_window
        raise AssertionError(f"unexpected hwnd {hwnd}")

    def ButtonControl(self, searchFromControl=None, Name=None, **kwargs):
        return self.search_button

    def EditControl(self, searchFromControl=None, Name=None, **kwargs):
        return searchFromControl.search_edit

    def ListControl(self, searchFromControl=None, AutomationId=None, **kwargs):
        return searchFromControl.search_list


class _FakeClock:
    def __init__(self, now: float = 1000.0):
        self.now = now

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += max(0.01, seconds)


class _FakeChatEdit:
    def __init__(self, state):
        self._state = state

    @property
    def Name(self):
        return self._state["title"]


def _search_uia_fixture(target: str = "'K", include_target: bool = True):
    search_button = _FakeUiaControl(
        "搜索",
        control_type="ButtonControl",
        rect=_FakeRect(700, 270, 736, 305),
    )
    main_window = _FakeUiaControl("微信")
    search_edit = _FakeUiaControl(
        "搜索",
        control_type="EditControl",
        rect=_FakeRect(0, 0, 100, 20),
    )
    items = [
        _FakeUiaControl("联系人", control_type="TextControl"),
        _FakeUiaControl("聊天记录", control_type="ListItemControl"),
    ]
    if include_target:
        items.append(
            _FakeUiaControl(
                target,
                control_type="ListItemControl",
                rect=_FakeRect(10, 10, 50, 30),
            )
        )
    search_list = _FakeUiaControl(
        automation_id="search_list",
        children=items,
    )
    popup_window = _FakeUiaControl("Weixin")
    popup_window.search_edit = search_edit
    popup_window.search_list = search_list
    return _FakeUiaModule(main_window, popup_window, search_button), search_edit


def _fake_search_bot(
    state,
    target: str,
    clicks: list,
    activate_calls: list,
    *,
    group_names=(),
    popup_open: bool = False,
    pids=None,
):
    pid_map = dict(pids or {})
    thread_map = {100: 10, 200: 20}
    if 0 not in pid_map:
        pid_map[0] = 100

    class FakeDword:
        value = 0

    class FakeCtypes:
        @staticmethod
        def byref(obj):
            return obj

    class FakeWintypes:
        DWORD = FakeDword

    class FakeUser32:
        def IsWindow(self, hwnd):
            return popup_open and hwnd == 654

        def PostMessageW(self, hwnd, msg, wparam, lparam):
            clicks.append(("post", hwnd, msg))

        def GetForegroundWindow(self):
            return state.get("foreground", 0)

        def GetWindowThreadProcessId(self, hwnd, pid):
            process_id = pid_map.get(hwnd, 100)
            if pid is None:
                return thread_map.get(process_id, 10)
            pid.value = process_id
            return 1

        def AttachThreadInput(self, my_thread, tid, attach):
            return True

        def SetWindowPos(self, hwnd, after, x, y, width, height, flags):
            return True

        def BringWindowToTop(self, hwnd):
            return True

        def SetForegroundWindow(self, hwnd):
            state["foreground"] = hwnd
            return True

    class FakeModule:
        user32 = FakeUser32()
        wintypes = FakeWintypes
        ctypes = FakeCtypes

        class kernel32:
            @staticmethod
            def GetCurrentThreadId():
                return 99

        def is_group_chat_name(self, name):
            return name in set(group_names)

        def activate_wechat(self, hwnd):
            activate_calls.append(hwnd)

        def post_click_client_point(self, hwnd, x, y):
            clicks.append((hwnd, x, y))
            state["foreground"] = 321
            if hwnd == 654:
                state["title"] = target

        def restore_user_foreground(self, previous_hwnd, current_hwnd):
            state.setdefault("restore_calls", []).append(
                (previous_hwnd, current_hwnd)
            )
            state["foreground"] = previous_hwnd
            return True

    return FakeModule()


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


@pytest.mark.parametrize(
    ("original", "expected_call"),
    [
        (_window_state(minimized=False, offscreen=False), "onscreen:activate=False"),
        (_window_state(minimized=True, offscreen=True), "none"),
        (_window_state(minimized=False, offscreen=True), "none"),
    ],
)
def test_temporary_offscreen_restores_original_window_state(monkeypatch, original, expected_call):
    calls = _patch_temporary_offscreen(monkeypatch, original)
    with backend.temporary_offscreen(reason="send.test") as info:
        assert info["before"] == original
    assert info["restore_target"] == (
        "offscreen" if original["offscreen"] else "minimized" if original["minimized"] else "onscreen"
    )
    assert info["foreground_before"] == 999
    assert info["foreground_restored"] is True
    if expected_call == "none":
        assert not [call for call in calls if call.startswith(("park", "show", "onscreen"))]
    else:
        assert expected_call in calls


def test_temporary_offscreen_raises_if_restore_fails(monkeypatch):
    original = _window_state()
    _patch_temporary_offscreen(monkeypatch, original)

    def fail_bring_onscreen(*args, **kwargs):
        raise RuntimeError("restore failed")

    monkeypatch.setattr(backend, "bring_onscreen", fail_bring_onscreen)
    with pytest.raises(backend.SendFailed, match="could not be restored"):
        with backend.temporary_offscreen():
            pass


def test_temporary_offscreen_preserves_body_exception(monkeypatch):
    original = _window_state()
    _patch_temporary_offscreen(monkeypatch, original)

    def fail_bring_onscreen(*args, **kwargs):
        raise RuntimeError("restore failed")

    monkeypatch.setattr(backend, "bring_onscreen", fail_bring_onscreen)
    with pytest.raises(ValueError, match="body failed"):
        with backend.temporary_offscreen() as info:
            raise ValueError("body failed")
    assert info["window_restored"] is False
    assert info["window_restore_error"] == "restore failed"


def test_fit_rect_keeps_valid_rect():
    assert backend._fit_rect_to_work_area(
        [512, 216, 1536, 1007], (0, 0, 2560, 1440)
    ) == [512, 216, 1536, 1007]


def test_fit_rect_centers_offscreen_rect():
    assert backend._fit_rect_to_work_area(
        [-3000, -3000, 1100, 750], (0, 0, 2560, 1440)
    ) == [680, 320, 1200, 800]


def test_fit_rect_clamps_oversized_rect():
    assert backend._fit_rect_to_work_area(
        [100, 100, 3000, 2000], (0, 0, 2560, 1440)
    ) == [0, 0, 2560, 1440]


def test_toggle_window_parks_when_visible(monkeypatch):
    monkeypatch.setattr(backend, "require_window", lambda: 321)
    monkeypatch.setattr(
        backend,
        "window_state",
        lambda hwnd: {"minimized": False, "offscreen": False, "readable": True},
    )
    monkeypatch.setattr(
        backend,
        "park_offscreen",
        lambda hwnd=None, restore_to=None: {
            "parked": True,
            "foreground_restored": True,
        },
    )
    result = backend.toggle_window()
    assert result["action"] == "offscreen"
    assert result["parked"] is True


def test_toggle_window_restores_when_offscreen(monkeypatch):
    monkeypatch.setattr(backend, "require_window", lambda: 321)
    monkeypatch.setattr(
        backend,
        "window_state",
        lambda hwnd: {"minimized": False, "offscreen": True, "readable": True},
    )
    monkeypatch.setattr(
        backend,
        "bring_onscreen",
        lambda hwnd=None, activate=True: {"onscreen": True, "activated": True},
    )
    result = backend.toggle_window()
    assert result["action"] == "onscreen"
    assert result["onscreen"] is True


def test_foreground_restore_target_uses_current_non_wechat():
    class FakeUser32:
        def GetForegroundWindow(self):
            return 555

    class FakeModule:
        user32 = FakeUser32()

    assert backend._foreground_restore_target(FakeModule(), 321) == 555


def test_foreground_restore_target_uses_saved_when_wechat_foreground(monkeypatch):
    class FakeUser32:
        def GetForegroundWindow(self):
            return 321

    class FakeModule:
        user32 = FakeUser32()

    monkeypatch.setattr(backend, "_saved_user_foreground", lambda: 777)
    assert backend._foreground_restore_target(FakeModule(), 321) == 777


def test_restore_user_foreground_does_not_steal_when_user_moved_away():
    calls = []

    class FakeUser32:
        def GetForegroundWindow(self):
            return 555

    class FakeModule:
        user32 = FakeUser32()

        def restore_user_foreground(self, previous_hwnd, hwnd):
            calls.append((previous_hwnd, hwnd))
            return True

    assert backend._restore_user_foreground(FakeModule(), 777, 321) is True
    assert calls == []


def test_restore_user_foreground_returns_false_without_previous():
    calls = []

    class FakeUser32:
        def GetForegroundWindow(self):
            return 321

    class FakeModule:
        user32 = FakeUser32()

        def restore_user_foreground(self, previous_hwnd, hwnd):
            calls.append((previous_hwnd, hwnd))
            return True

    assert backend._restore_user_foreground(FakeModule(), 0, 321) is False
    assert calls == []


def test_capture_retries_empty_printwindow_image(monkeypatch):
    attempts = []

    class FakeImage:
        size = (100, 100)

    class FakeRect:
        left = 10
        top = 10

    class FakeModule:
        def grab_wechat_window(self, hwnd):
            attempts.append(hwnd)
            if len(attempts) < 3:
                return None, None, 1.0
            return FakeImage(), FakeRect(), 1.0

        def get_wechat_hwnd(self):
            return 321, 4

    monkeypatch.setattr(backend, "bot", lambda: FakeModule())
    monkeypatch.setattr(backend, "require_window", lambda: 321)
    monkeypatch.setattr(backend, "window_state", lambda hwnd: _window_state())
    monkeypatch.setattr(backend.time, "sleep", lambda seconds: None)

    image, info = backend.capture()
    assert image.size == (100, 100)
    assert info.width == 100
    assert attempts == [321, 321, 321]


def test_capture_retries_all_black_image(monkeypatch):
    attempts = []
    black = Image.new("RGB", (100, 100), (0, 0, 0))
    white = Image.new("RGB", (100, 100), (255, 255, 255))

    class FakeRect:
        left = 10
        top = 10

    class FakeModule:
        def grab_wechat_window(self, hwnd):
            attempts.append(hwnd)
            image = black if len(attempts) < 3 else white
            return image, FakeRect(), 1.0

        def get_wechat_hwnd(self):
            return 321, 4

    monkeypatch.setattr(backend, "bot", lambda: FakeModule())
    monkeypatch.setattr(backend, "require_window", lambda: 321)
    monkeypatch.setattr(backend, "window_state", lambda hwnd: _window_state())
    monkeypatch.setattr(backend.time, "sleep", lambda seconds: None)

    image, info = backend.capture()
    assert image.getpixel((0, 0)) == (255, 255, 255)
    assert info.width == 100
    assert attempts == [321, 321, 321]


def test_capture_rejects_all_black_image_after_retries(monkeypatch):
    black = Image.new("RGB", (100, 100), (0, 0, 0))

    class FakeRect:
        left = 10
        top = 10

    class FakeModule:
        def grab_wechat_window(self, hwnd):
            return black, FakeRect(), 1.0

        def get_wechat_hwnd(self):
            return 321, 4

    monkeypatch.setattr(backend, "bot", lambda: FakeModule())
    monkeypatch.setattr(backend, "require_window", lambda: 321)
    monkeypatch.setattr(backend, "window_state", lambda hwnd: _window_state())
    monkeypatch.setattr(backend.time, "sleep", lambda seconds: None)

    with pytest.raises(backend.WeChatNotFound, match="all-black"):
        backend.capture()


def test_send_text_background_failure_does_not_use_foreground(monkeypatch):
    attempts = []

    @contextmanager
    def fake_send_lock(timeout=30.0):
        yield

    def fake_background(*args, **kwargs):
        attempts.append("background")
        raise backend.BackgroundUnavailable("UIA unavailable")

    def fake_foreground(*args, **kwargs):
        attempts.append("foreground")
        return {"sent": True}

    monkeypatch.setattr(backend, "send_lock", fake_send_lock)
    monkeypatch.setattr(backend, "_send_text_background", fake_background)
    monkeypatch.setattr(backend, "_send_text_locked", fake_foreground)
    with pytest.raises(backend.BackgroundUnavailable) as exc_info:
        backend.send_text("好友备注A", "你好")
    assert attempts == ["background"]
    assert "--foreground" in exc_info.value.hint


def test_send_text_foreground_explicit_opt_in(monkeypatch):
    attempts = []

    @contextmanager
    def fake_send_lock(timeout=30.0):
        yield

    def fake_background(*args, **kwargs):
        attempts.append("background")
        raise backend.BackgroundUnavailable("UIA unavailable")

    def fake_foreground(*args, **kwargs):
        attempts.append("foreground")
        return {"sent": True}

    monkeypatch.setattr(backend, "send_lock", fake_send_lock)
    monkeypatch.setattr(backend, "_send_text_background", fake_background)
    monkeypatch.setattr(backend, "_send_text_locked", fake_foreground)
    result = backend.send_text("好友备注A", "你好", foreground=True)
    assert result["sent"] is True
    assert attempts == ["background", "foreground"]


def test_send_text_never_unminimizes_window(monkeypatch):
    @contextmanager
    def fake_send_lock(timeout=30.0):
        yield

    def fake_background(*args, **kwargs):
        raise backend.BackgroundUnavailable("WeChat is minimized")

    require_window_calls = []
    monkeypatch.setattr(backend, "send_lock", fake_send_lock)
    monkeypatch.setattr(backend, "_send_text_background", fake_background)
    monkeypatch.setattr(
        backend,
        "require_window",
        lambda: require_window_calls.append(True) or 1,
    )
    with pytest.raises(backend.BackgroundUnavailable):
        backend.send_text("好友备注A", "你好")
    assert require_window_calls == []


def test_foreground_text_send_requires_config_opt_in(monkeypatch):
    monkeypatch.setattr(backend, "assert_sendable", lambda *args, **kwargs: None)
    with pytest.raises(backend.SendFailed, match="allow_foreground_send"):
        backend._send_text_locked(
            "好友备注A",
            "你好",
            foreground=True,
            cfg=_cfg(),
        )


def test_foreground_attachment_send_requires_config_opt_in(tmp_path):
    source = tmp_path / "a.png"
    source.write_bytes(b"x")
    with pytest.raises(backend.SendFailed, match="allow_foreground_send"):
        backend.send_attachment(
            "好友备注A",
            [source],
            foreground=True,
            cfg=_cfg(),
        )


def test_attachment_default_uses_hidden_dialog(monkeypatch, tmp_path):
    source = tmp_path / "a.png"
    source.write_bytes(b"x")
    calls = []

    def fake_dialog(*args, **kwargs):
        calls.append("dialog")
        return {"sent": True, "hidden_dialog": True}

    monkeypatch.setattr(backend, "_send_attachment_via_dialog", fake_dialog)
    monkeypatch.setattr(
        backend,
        "_send_attachment_locked",
        lambda *args, **kwargs: pytest.fail("foreground path used by default"),
    )
    result = backend.send_attachment("好友备注A", [source], cfg=_cfg())
    assert result["hidden_dialog"] is True
    assert calls == ["dialog"]


def test_hidden_dialog_path_does_not_activate_main_window(monkeypatch, tmp_path):
    source = tmp_path / "a.png"
    source.write_bytes(b"x")

    class FakeUser32:
        def GetForegroundWindow(self):
            return 999

    class FakeModule:
        user32 = FakeUser32()

        def activate_wechat(self, hwnd):
            pytest.fail("hidden dialog path activated the main window")

    class FakeValuePattern:
        Value = ""

    class FakeEdit:
        def GetValuePattern(self):
            return FakeValuePattern()

    monkeypatch.setattr(backend, "assert_sendable", lambda *args, **kwargs: None)
    monkeypatch.setattr(backend, "bot", lambda: FakeModule())
    monkeypatch.setattr(backend, "require_window", lambda: 321)
    monkeypatch.setattr(
        backend,
        "window_state",
        lambda hwnd: {
            "minimized": False,
            "offscreen": True,
            "left": 2580,
            "top": 20,
        },
    )
    monkeypatch.setattr(backend, "_active_title_any", lambda hwnd: "好友备注A")
    monkeypatch.setattr(backend, "is_group_strict", lambda name: False)
    monkeypatch.setattr(backend, "_input_is_empty", lambda hwnd: True)
    monkeypatch.setattr(backend, "_attach_one_via_dialog", lambda hwnd, path: None)
    monkeypatch.setattr(
        backend, "_uia_input_control", lambda hwnd: (None, FakeEdit())
    )
    monkeypatch.setattr(backend, "_post_enter", lambda hwnd: None)

    result = backend._send_attachment_via_dialog(
        "好友备注A",
        [source],
        cfg=_cfg(),
    )
    assert result["hidden_dialog"] is True
    assert result["sent"] is True


def test_hidden_dialog_aborts_if_user_typed_text(monkeypatch, tmp_path):
    source = tmp_path / "a.png"
    source.write_bytes(b"x")

    class FakeUser32:
        def GetForegroundWindow(self):
            return 999

    class FakeModule:
        user32 = FakeUser32()

    class FakeValuePattern:
        Value = "jix"

    class FakeEdit:
        def GetValuePattern(self):
            return FakeValuePattern()

    monkeypatch.setattr(backend, "assert_sendable", lambda *args, **kwargs: None)
    monkeypatch.setattr(backend, "bot", lambda: FakeModule())
    monkeypatch.setattr(backend, "require_window", lambda: 321)
    monkeypatch.setattr(
        backend,
        "window_state",
        lambda hwnd: {
            "minimized": False,
            "offscreen": True,
            "left": 2580,
            "top": 20,
        },
    )
    monkeypatch.setattr(backend, "_active_title_any", lambda hwnd: "好友备注A")
    monkeypatch.setattr(backend, "is_group_strict", lambda name: False)
    monkeypatch.setattr(backend, "_input_is_empty", lambda hwnd: True)
    monkeypatch.setattr(backend, "_attach_one_via_dialog", lambda hwnd, path: None)
    monkeypatch.setattr(
        backend, "_uia_input_control", lambda hwnd: (None, FakeEdit())
    )
    monkeypatch.setattr(
        backend, "_restore_foreground_if_wechat", lambda *args, **kwargs: True
    )
    monkeypatch.setattr(
        backend,
        "_post_enter",
        lambda hwnd: pytest.fail("Enter must not be pressed when the user typed text"),
    )

    with pytest.raises(backend.SendFailed, match="user-typed text"):
        backend._send_attachment_via_dialog(
            "好友备注A",
            [source],
            cfg=_cfg(),
        )


def test_send_wrappers_do_not_park_or_activate_by_default(monkeypatch, tmp_path):
    source = tmp_path / "report.xlsm"
    source.write_bytes(b"x")
    image = tmp_path / "a.png"
    image.write_bytes(b"x")
    events = []

    @contextmanager
    def forbidden_temporary_offscreen(*args, **kwargs):
        events.append("temporary_offscreen")
        yield {}

    def forbidden_action(name):
        def action(*args, **kwargs):
            events.append(name)
            return {}

        return action

    def accept_backend(*args, **kwargs):
        return {"sent": True, "verified": None, "verification": "pending_db", "started_at": int(time.time())}

    class FakeModule:
        def activate_wechat(self, hwnd):
            events.append("activate")

    monkeypatch.setattr(backend, "temporary_offscreen", forbidden_temporary_offscreen)
    monkeypatch.setattr(backend, "park_offscreen", forbidden_action("park"))
    monkeypatch.setattr(backend, "bot", lambda: FakeModule())
    monkeypatch.setattr(backend, "send_text", accept_backend)
    monkeypatch.setattr(backend, "send_file", accept_backend)
    monkeypatch.setattr(backend, "send_image", accept_backend)
    monkeypatch.setattr(send, "_db_verify", lambda *args, **kwargs: {"verified": True, "verification": "db_message"})

    send.send_text("好友备注A", "你好")
    send.send_text("好友备注A", "你好", dry_run=True)
    send.send_file("好友备注A", source)
    send.send_image("好友备注A", [image])
    assert events == []


def test_restore_window_restores_user_foreground(monkeypatch):
    calls = []
    foreground = {"hwnd": 777}
    state = {
        "minimized": False,
        "offscreen": True,
        "readable": True,
        "left": -3000,
        "top": -3000,
        "width": 1200,
        "height": 800,
    }

    class FakeDword:
        value = 0

    class FakeCtypes:
        @staticmethod
        def byref(obj):
            return obj

    class FakeWintypes:
        DWORD = FakeDword

    def fake_window_state(hwnd=None):
        return {
            "hwnd": 321,
            "visible": True,
            "minimized": state["minimized"],
            "offscreen": state["offscreen"],
            "width": state["width"],
            "height": state["height"],
            "left": state["left"],
            "top": state["top"],
            "readable": state["readable"],
        }

    class FakeUser32:
        def GetForegroundWindow(self):
            return foreground["hwnd"]

        def GetWindowThreadProcessId(self, hwnd, arg):
            pid = 100 if hwnd in {777, 321, 0} else 200
            if arg is None:
                return 10 if pid == 100 else 20
            arg.value = pid
            return 1

        def AttachThreadInput(self, my_thread, tid, attach):
            return True

        def SetWindowPos(self, hwnd, after, x, y, width, height, flags):
            return True

        def BringWindowToTop(self, hwnd):
            return True

        def SetForegroundWindow(self, hwnd):
            foreground["hwnd"] = hwnd
            return True

        def ShowWindow(self, hwnd, code):
            state.update(minimized=False, offscreen=False, readable=True, left=100, top=100)
            foreground["hwnd"] = 321
            return True

        def SetWindowPos(self, hwnd, insert_after, left, top, width, height, flags):
            state.update(left=left, top=top, width=width, height=height, offscreen=False, readable=True)
            return True

        def GetSystemMetrics(self, index):
            return 1920 if index == 0 else 1080

    class FakeModule:
        user32 = FakeUser32()
        wintypes = FakeWintypes
        ctypes = FakeCtypes

        class kernel32:
            @staticmethod
            def GetCurrentThreadId():
                return 99

    monkeypatch.setattr(backend, "bot", lambda: FakeModule())
    monkeypatch.setattr(backend, "require_window", lambda: 321)
    monkeypatch.setattr(backend, "window_state", fake_window_state)
    monkeypatch.setattr(backend, "_saved_onscreen_rect", lambda: [100, 100, 1200, 800])

    result = backend.restore_window()
    assert result["restored"] is True
    assert result["foreground_before"] == 777
    assert result["foreground_restored"] is True
    assert foreground["hwnd"] == 777


def test_park_offscreen_restores_user_foreground(monkeypatch):
    calls = []
    show_codes = []
    foreground = {"hwnd": 888}
    state = {
        "left": 100,
        "top": 100,
        "width": 1200,
        "height": 800,
        "minimized": True,
    }

    class FakeDword:
        value = 0

    class FakeCtypes:
        @staticmethod
        def byref(obj):
            return obj

    class FakeWintypes:
        DWORD = FakeDword

    def fake_window_state(hwnd=None):
        return {
            "hwnd": 321,
            "visible": True,
            "minimized": state["minimized"],
            "offscreen": state["left"] <= -1000,
            "width": state["width"],
            "height": state["height"],
            "left": state["left"],
            "top": state["top"],
            "readable": not state["minimized"],
        }

    class FakeUser32:
        def GetForegroundWindow(self):
            return foreground["hwnd"]

        def GetWindowThreadProcessId(self, hwnd, arg):
            pid = 100 if hwnd in {888, 321, 0} else 200
            if arg is None:
                return 10 if pid == 100 else 20
            arg.value = pid
            return 1

        def AttachThreadInput(self, my_thread, tid, attach):
            return True

        def BringWindowToTop(self, hwnd):
            return True

        def SetForegroundWindow(self, hwnd):
            foreground["hwnd"] = hwnd
            return True

        def ShowWindow(self, hwnd, code):
            show_codes.append(code)
            state["minimized"] = False
            return True

        def SetWindowPos(self, hwnd, insert_after, left, top, width, height, flags):
            state.update(left=left, top=top, width=width, height=height)
            foreground["hwnd"] = 321
            return True

    class FakeModule:
        user32 = FakeUser32()
        wintypes = FakeWintypes
        ctypes = FakeCtypes

        class kernel32:
            @staticmethod
            def GetCurrentThreadId():
                return 99

    monkeypatch.setattr(backend, "bot", lambda: FakeModule())
    monkeypatch.setattr(backend, "require_window", lambda: 321)
    monkeypatch.setattr(backend, "window_state", fake_window_state)
    monkeypatch.setattr(backend, "_save_onscreen_rect", lambda rect: None)
    monkeypatch.setattr(backend.time, "sleep", lambda seconds: None)

    result = backend.park_offscreen()
    assert result["parked"] is True
    assert result["foreground_before"] == 888
    assert result["foreground_restored"] is True
    assert foreground["hwnd"] == 888
    assert show_codes == [4]


def test_background_text_send_restores_stolen_foreground(monkeypatch):
    state = {"value": "", "foreground": 777}
    calls = []

    class FakeTime:
        def sleep(self, seconds):
            return None

        def time(self):
            return 1000.0

    class ValuePattern:
        @property
        def Value(self):
            return state["value"]

    class Edit:
        Name = "好友备注A"

        def GetValuePattern(self):
            return ValuePattern()

    class FakeDword:
        value = 0

    class FakeCtypes:
        @staticmethod
        def byref(obj):
            return obj

    class FakeWintypes:
        DWORD = FakeDword

    class FakeUser32:
        def GetForegroundWindow(self):
            return state["foreground"]

        def GetWindowThreadProcessId(self, hwnd, arg):
            if arg is None:
                return 10
            arg.value = 100
            return 1

        def AttachThreadInput(self, my_thread, tid, attach):
            return True

        def SetWindowPos(self, hwnd, after, x, y, width, height, flags):
            return True

        def BringWindowToTop(self, hwnd):
            return True

        def SetForegroundWindow(self, hwnd):
            state["foreground"] = hwnd
            return True

    class FakeModule:
        user32 = FakeUser32()
        wintypes = FakeWintypes
        ctypes = FakeCtypes

        class kernel32:
            @staticmethod
            def GetCurrentThreadId():
                return 99

        def post_click_client_point(self, hwnd, x, y):
            state["foreground"] = hwnd

        def restore_user_foreground(self, previous_hwnd, hwnd):
            calls.append((previous_hwnd, hwnd))
            state["foreground"] = previous_hwnd
            return True

    def fake_unicode(hwnd, text):
        state["value"] = text

    def fake_enter(hwnd):
        state["value"] = ""

    monkeypatch.setattr(backend, "bot", lambda: FakeModule())
    monkeypatch.setattr(backend, "require_window", lambda: 321)
    monkeypatch.setattr(backend, "window_state", lambda hwnd=None: _window_state())
    monkeypatch.setattr(backend, "assert_sendable", lambda *args, **kwargs: None)
    monkeypatch.setattr(backend, "load_config", lambda: {})
    monkeypatch.setattr(backend, "_uia_input_control", lambda hwnd: (None, Edit()))
    monkeypatch.setattr(backend, "_uia_input_client_point", lambda hwnd, edit: (10, 10))
    monkeypatch.setattr(backend, "_post_unicode_chars", fake_unicode)
    monkeypatch.setattr(backend, "_post_enter", fake_enter)
    monkeypatch.setattr(backend, "time", FakeTime())

    result = backend._send_text_background("好友备注A", "你好")
    assert result["sent"] is True
    assert result["foreground_before"] == 777
    assert result["foreground_after"] == 321
    assert result["foreground_restored"] is True
    assert state["foreground"] == 777


def test_background_text_restores_foreground_when_open_contact_fails(monkeypatch):
    state = {"foreground": 777}
    calls = []

    class FakeTime:
        def sleep(self, seconds):
            return None

        def time(self):
            return 1000.0

    class MismatchEdit:
        Name = "其他会话"

        def GetValuePattern(self):
            raise AssertionError("must not read the input box")

    class FakeDword:
        value = 0

    class FakeCtypes:
        @staticmethod
        def byref(obj):
            return obj

    class FakeWintypes:
        DWORD = FakeDword

    class FakeUser32:
        def GetForegroundWindow(self):
            return state["foreground"]

        def GetWindowThreadProcessId(self, hwnd, pid):
            if pid is None:
                return 10
            pid.value = 100
            return 1

        def AttachThreadInput(self, my_thread, tid, attach):
            return True

        def SetWindowPos(self, hwnd, after, x, y, width, height, flags):
            return True

        def BringWindowToTop(self, hwnd):
            return True

        def SetForegroundWindow(self, hwnd):
            state["foreground"] = hwnd
            return True

    class FakeModule:
        user32 = FakeUser32()
        wintypes = FakeWintypes
        ctypes = FakeCtypes

        class kernel32:
            @staticmethod
            def GetCurrentThreadId():
                return 99

        def restore_user_foreground(self, previous_hwnd, hwnd):
            calls.append((previous_hwnd, hwnd))
            state["foreground"] = previous_hwnd
            return True

    def fake_open_contact(target, cfg=None):
        state["foreground"] = 321
        raise backend.TargetMismatch("cannot open target")

    monkeypatch.setattr(backend, "bot", lambda: FakeModule())
    monkeypatch.setattr(backend, "require_window", lambda: 321)
    monkeypatch.setattr(backend, "window_state", lambda hwnd=None: _window_state())
    monkeypatch.setattr(backend, "assert_sendable", lambda *args, **kwargs: None)
    monkeypatch.setattr(backend, "load_config", lambda: {})
    monkeypatch.setattr(backend, "_uia_input_control", lambda hwnd: (None, MismatchEdit()))
    monkeypatch.setattr(backend, "open_contact", fake_open_contact)
    monkeypatch.setattr(backend, "time", FakeTime())

    with pytest.raises(backend.TargetMismatch, match="cannot open target"):
        backend._send_text_background("好友备注A", "你好")
    assert state["foreground"] == 777


def test_background_text_uia_failure_does_not_open_contact(monkeypatch):
    open_calls = []

    class FakeUser32:
        def GetForegroundWindow(self):
            return 777

    class FakeModule:
        user32 = FakeUser32()

        def restore_user_foreground(self, previous_hwnd, hwnd):
            return True

    def fake_uia(hwnd):
        raise backend.BackgroundUnavailable("uiautomation is not installed")

    monkeypatch.setattr(backend, "bot", lambda: FakeModule())
    monkeypatch.setattr(backend, "require_window", lambda: 321)
    monkeypatch.setattr(backend, "window_state", lambda hwnd=None: _window_state())
    monkeypatch.setattr(backend, "assert_sendable", lambda *args, **kwargs: None)
    monkeypatch.setattr(backend, "load_config", lambda: {})
    monkeypatch.setattr(backend, "_uia_input_control", fake_uia)
    monkeypatch.setattr(
        backend,
        "open_contact",
        lambda *args, **kwargs: open_calls.append((args, kwargs)),
    )

    with pytest.raises(backend.BackgroundUnavailable, match="not installed"):
        backend._send_text_background("好友备注A", "你好")
    assert open_calls == []


def test_find_search_window_uses_enum_windows(monkeypatch):
    class FakeDword:
        value = 0

    class FakeRect:
        left = 0
        top = 0
        right = 0
        bottom = 0

    class FakeBuffer:
        value = ""

    class FakeCtypes:
        @staticmethod
        def byref(obj):
            return obj

        @staticmethod
        def create_unicode_buffer(size):
            return FakeBuffer()

    class FakeWintypes:
        DWORD = FakeDword
        RECT = FakeRect

    class FakeUser32:
        def GetWindowThreadProcessId(self, hwnd, pid):
            pid.value = 100
            return 1

        def IsWindowVisible(self, hwnd):
            return hwnd in {654, 777}

        def GetWindowTextW(self, hwnd, buf, size):
            buf.value = {654: "Weixin", 777: "微信"}.get(hwnd, "")

        def GetWindowRect(self, hwnd, rect):
            width, height = {654: (460, 281), 777: (1536, 1007)}.get(
                hwnd, (10, 10)
            )
            rect.left = 0
            rect.top = 0
            rect.right = width
            rect.bottom = height

        def EnumWindows(self, callback, lparam):
            for hwnd in (321, 654, 777):
                callback(hwnd, lparam)
            return True

    class FakeModule:
        user32 = FakeUser32()
        wintypes = FakeWintypes
        ctypes = FakeCtypes
        WNDENUMPROC = staticmethod(lambda fn: fn)

    monkeypatch.setattr(backend, "bot", lambda: FakeModule())
    assert backend._find_search_window(321, timeout=0.1) == 654


def test_open_contact_uses_uia_search_when_sidebar_missing(monkeypatch):
    state = {"title": "其他", "foreground": 999}
    clicks = []
    activate_calls = []
    fake_auto, search_edit = _search_uia_fixture("'K", include_target=True)
    fake_bot = _fake_search_bot(state, "'K", clicks, activate_calls)

    monkeypatch.setitem(sys.modules, "uiautomation", fake_auto)
    monkeypatch.setattr(backend, "bot", lambda: fake_bot)
    monkeypatch.setattr(backend, "require_window", lambda: 321)
    monkeypatch.setattr(
        backend, "_uia_input_control", lambda hwnd: (None, _FakeChatEdit(state))
    )
    monkeypatch.setattr(
        backend, "_uia_input_client_point", lambda hwnd, control: (10, 10)
    )
    monkeypatch.setattr(
        backend, "_find_search_window", lambda hwnd, timeout=2.0: 654
    )
    monkeypatch.setattr(
        backend, "park_offscreen", lambda *args, **kwargs: clicks.append("park")
    )
    monkeypatch.setattr(backend, "time", _FakeClock())

    result = backend.open_contact(
        "'K", cfg=_cfg(whitelist=["'K"], allow_transient_focus=True)
    )
    assert result["via"] == "uia_search"
    assert result["active_title"] == "'K"
    assert result["foreground_before"] == 999
    assert result["foreground_restored"] is True
    assert search_edit.GetValuePattern().value == "'K"
    assert (321, 10, 10) in clicks
    assert (654, 10, 10) in clicks
    assert activate_calls == []
    assert "park" not in clicks
    assert state["foreground"] == 999
    assert state["foreground"] == 999


def test_open_contact_falls_back_to_ocr_when_search_window_missing(monkeypatch):
    state = {"title": "其他", "foreground": 999}
    clicks = []
    activate_calls = []
    fake_auto, _ = _search_uia_fixture("'K", include_target=True)
    fake_bot = _fake_search_bot(state, "'K", clicks, activate_calls)

    monkeypatch.setitem(sys.modules, "uiautomation", fake_auto)
    monkeypatch.setattr(backend, "bot", lambda: fake_bot)
    monkeypatch.setattr(backend, "require_window", lambda: 321)
    monkeypatch.setattr(
        backend, "_uia_input_control", lambda hwnd: (None, _FakeChatEdit(state))
    )
    monkeypatch.setattr(
        backend, "_uia_input_client_point", lambda hwnd, control: (10, 10)
    )
    monkeypatch.setattr(
        backend, "_find_search_window", lambda hwnd, timeout=2.0: None
    )
    ocr_calls = []
    monkeypatch.setattr(
        backend,
        "_open_contact_via_ocr",
        lambda hwnd, target: ocr_calls.append((hwnd, target))
        or {"switched": True, "via": "ocr", "active_title": target},
    )

    result = backend.open_contact(
        "'K", cfg=_cfg(whitelist=["'K"], allow_transient_focus=True)
    )
    assert result["via"] == "ocr"
    assert ocr_calls == [(321, "'K")]
    assert (321, 10, 10) in clicks
    assert state["foreground"] == 999
    assert state["foreground"] == 999


def test_open_contact_search_no_result_raises_target_mismatch(monkeypatch):
    state = {"title": "其他", "foreground": 999}
    clicks = []
    activate_calls = []
    fake_auto, _ = _search_uia_fixture("'K", include_target=False)
    fake_bot = _fake_search_bot(
        state, "'K", clicks, activate_calls, popup_open=True
    )

    monkeypatch.setitem(sys.modules, "uiautomation", fake_auto)
    monkeypatch.setattr(backend, "bot", lambda: fake_bot)
    monkeypatch.setattr(backend, "require_window", lambda: 321)
    monkeypatch.setattr(
        backend, "_uia_input_control", lambda hwnd: (None, _FakeChatEdit(state))
    )
    monkeypatch.setattr(
        backend, "_uia_input_client_point", lambda hwnd, control: (10, 10)
    )
    monkeypatch.setattr(
        backend, "_find_search_window", lambda hwnd, timeout=2.0: 654
    )
    monkeypatch.setattr(backend, "time", _FakeClock())
    ocr_calls = []
    monkeypatch.setattr(
        backend,
        "_open_contact_via_ocr",
        lambda *args, **kwargs: ocr_calls.append(args) or {"via": "ocr"},
    )

    with pytest.raises(
        backend.TargetMismatch, match="not found in WeChat search results"
    ):
        backend.open_contact(
            "'K", cfg=_cfg(whitelist=["'K"], allow_transient_focus=True)
        )
    assert ocr_calls == []
    assert state["foreground"] == 999
    assert state["foreground"] == 999
    post_targets = [
        item[1] for item in clicks if isinstance(item, tuple) and item[0] == "post"
    ]
    assert post_targets
    assert all(target == 654 for target in post_targets)


def test_open_contact_rejects_group_title_before_search(monkeypatch):
    state = {"title": "群聊A"}
    search_calls = []
    ocr_calls = []
    fake_bot = _fake_search_bot(
        state, "好友备注A", [], [], group_names={"群聊A"}
    )

    monkeypatch.setattr(backend, "bot", lambda: fake_bot)
    monkeypatch.setattr(backend, "require_window", lambda: 321)
    monkeypatch.setattr(
        backend, "_uia_input_control", lambda hwnd: (None, _FakeChatEdit(state))
    )
    monkeypatch.setattr(
        backend,
        "_open_contact_via_search",
        lambda *args, **kwargs: search_calls.append(args) or {},
    )
    monkeypatch.setattr(
        backend,
        "_open_contact_via_ocr",
        lambda *args, **kwargs: ocr_calls.append(args) or {},
    )

    with pytest.raises(backend.TargetMismatch, match="group"):
        backend.open_contact("好友备注A", cfg=_cfg())
    assert search_calls == []
    assert ocr_calls == []


def test_open_contact_defaults_to_ocr_without_transient_focus(monkeypatch):
    state = {"title": "其他会话", "foreground": 999}
    ocr_calls = []
    search_calls = []
    monkeypatch.setattr(backend, "require_window", lambda: 321)
    monkeypatch.setattr(backend, "is_group_strict", lambda name: False)
    monkeypatch.setattr(
        backend, "_uia_input_control", lambda hwnd: (None, _FakeChatEdit(state))
    )
    monkeypatch.setattr(
        backend,
        "_open_contact_via_ocr",
        lambda hwnd, target: ocr_calls.append((hwnd, target))
        or {"switched": True, "via": "ocr", "active_title": target},
    )
    monkeypatch.setattr(
        backend,
        "_open_contact_via_search",
        lambda *args, **kwargs: search_calls.append(args) or {},
    )

    result = backend.open_contact("好友备注A", cfg=_cfg())
    assert result["via"] == "ocr"
    assert ocr_calls == [(321, "好友备注A")]
    assert search_calls == []


def test_restore_foreground_if_wechat_does_not_steal_after_user_switch():
    state = {"title": "", "foreground": 555}
    fake_bot = _fake_search_bot(
        state, "", [], [], pids={321: 100, 555: 200}
    )

    assert backend._restore_foreground_if_wechat(fake_bot, 777, 321) is True
    assert state["foreground"] == 555
    assert "restore_calls" not in state


def test_restore_foreground_if_wechat_returns_false_without_previous():
    state = {"title": "", "foreground": 321}
    fake_bot = _fake_search_bot(state, "", [], [], pids={321: 100})

    assert backend._restore_foreground_if_wechat(fake_bot, 0, 321) is False
    assert state["foreground"] == 321
    assert "restore_calls" not in state


def test_force_foreground_uses_attach_thread_input():
    calls = []
    state = {"foreground": 321}

    class FakeDword:
        value = 0

    class FakeCtypes:
        @staticmethod
        def byref(obj):
            return obj

    class FakeWintypes:
        DWORD = FakeDword

    class FakeUser32:
        def GetForegroundWindow(self):
            return state["foreground"]

        def GetWindowThreadProcessId(self, hwnd, arg):
            if arg is None:
                return 10 if hwnd == 723536 else 20
            arg.value = 10 if hwnd == 723536 else 20
            return 1

        def AttachThreadInput(self, my_thread, tid, attach):
            calls.append(("attach", my_thread, tid, bool(attach)))
            return True

        def SetWindowPos(self, hwnd, after, x, y, width, height, flags):
            calls.append(("setpos", hwnd, flags))

        def BringWindowToTop(self, hwnd):
            calls.append(("top", hwnd))

        def SetForegroundWindow(self, hwnd):
            calls.append(("foreground", hwnd))
            state["foreground"] = hwnd
            return True

    class FakeKernel32:
        @staticmethod
        def GetCurrentThreadId():
            return 99

    class FakeModule:
        user32 = FakeUser32()
        wintypes = FakeWintypes
        ctypes = FakeCtypes
        kernel32 = FakeKernel32

    assert backend._force_foreground(FakeModule(), 723536, previous_hwnd=723536) is True
    assert ("attach", 99, 10, True) in calls
    assert ("attach", 99, 20, True) in calls
    assert ("attach", 99, 10, False) in calls
    assert ("attach", 99, 20, False) in calls
    assert ("setpos", 723536, 0x0001 | 0x0002 | 0x0040) in calls
    assert ("top", 723536) in calls
    assert ("foreground", 723536) in calls


def test_restore_foreground_if_wechat_forces_openbot_foreground():
    state = {"foreground": 198708}
    restore_calls = []

    class FakeDword:
        value = 0

    class FakeCtypes:
        @staticmethod
        def byref(obj):
            return obj

    class FakeWintypes:
        DWORD = FakeDword

    class FakeUser32:
        def GetForegroundWindow(self):
            return state["foreground"]

        def GetWindowThreadProcessId(self, hwnd, arg):
            pid = 100 if hwnd in {198708, 723536} else 200
            if arg is None:
                return 10 if pid == 100 else 30
            arg.value = pid
            return 1

        def AttachThreadInput(self, my_thread, tid, attach):
            return True

        def SetWindowPos(self, hwnd, after, x, y, width, height, flags):
            return True

        def BringWindowToTop(self, hwnd):
            return True

        def SetForegroundWindow(self, hwnd):
            restore_calls.append(hwnd)
            state["foreground"] = hwnd
            return True

    class FakeKernel32:
        @staticmethod
        def GetCurrentThreadId():
            return 99

    class FakeModule:
        user32 = FakeUser32()
        wintypes = FakeWintypes
        ctypes = FakeCtypes
        kernel32 = FakeKernel32

    assert backend._restore_foreground_if_wechat(FakeModule(), 723536, 198708) is True
    assert restore_calls == [723536]
    assert state["foreground"] == 723536


def test_send_text_restores_focus_after_db_verify(monkeypatch):
    calls = []
    monkeypatch.setattr(
        backend,
        "send_text",
        lambda target, text, **kwargs: {
            "sent": True,
            "background": True,
            "started_at": int(time.time()),
            "foreground_before": 723536,
            "foreground_after": 723536,
            "foreground_restored": True,
            "hwnd": 198708,
        },
    )
    monkeypatch.setattr(
        send,
        "_db_verify",
        lambda *args, **kwargs: {"verified": True, "verification": "db_message"},
    )
    monkeypatch.setattr(
        backend,
        "restore_foreground_if_wechat",
        lambda previous, hwnd: calls.append((previous, hwnd)) or True,
    )

    result = send.send_text("好友备注A", "你好")
    assert calls == [(723536, 198708)]
    assert result["foreground_restored_after_verify"] is True
    assert result["foreground_restored"] is True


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


def test_cli_auto_offscreen_policy():
    assert (
        wechat_cli._auto_offscreen_enabled(
            "state", restore=False, dry_run=False, default=True
        )
        is True
    )
    assert (
        wechat_cli._auto_offscreen_enabled(
            "send", restore=False, dry_run=False, default=True
        )
        is False
    )
    assert (
        wechat_cli._auto_offscreen_enabled(
            "reply", restore=False, dry_run=False, default=True
        )
        is False
    )
    assert (
        wechat_cli._auto_offscreen_enabled(
            "state", restore=False, dry_run=True, default=True
        )
        is False
    )
    assert (
        wechat_cli._auto_offscreen_enabled(
            "state", restore=True, dry_run=False, default=True
        )
        is False
    )
    assert (
        wechat_cli._auto_offscreen_enabled(
            "state", restore=False, dry_run=False, default=False
        )
        is False
    )


def test_cli_dry_run_does_not_auto_park(monkeypatch):
    parked = []
    monkeypatch.setattr(backend, "default_offscreen", lambda: True)
    monkeypatch.setattr(backend, "park_offscreen", lambda: parked.append(True))
    monkeypatch.setattr(wechat_cli, "_call", lambda *args, **kwargs: [])

    result = CliRunner().invoke(
        wechat_cli.cli, ["--dry-run", "--json", "contacts", "list"]
    )
    assert result.exit_code == 0, result.output
    assert parked == []


@pytest.mark.parametrize(
    ("argv", "payload"),
    [
        (
            ["send", "text", "-t", "好友备注A", "--text", "你好"],
            {"sent": True, "verified": True, "target": "好友备注A", "text": "你好"},
        ),
        (
            ["reply", "auto", "-t", "好友备注A"],
            {"sent": True, "verified": True, "draft": "在的"},
        ),
    ],
)
def test_cli_default_offscreen_does_not_auto_park_send_or_reply(
    monkeypatch, argv, payload
):
    parked = []
    monkeypatch.setattr(backend, "default_offscreen", lambda: True)
    monkeypatch.setattr(backend, "park_offscreen", lambda: parked.append(True))
    monkeypatch.setattr(wechat_cli, "_call", lambda *args, **kwargs: payload)

    result = CliRunner().invoke(wechat_cli.cli, ["--json", *argv])
    assert result.exit_code == 0, result.output
    assert parked == []


def test_send_dry_run_does_not_send(monkeypatch):
    calls = []

    def fake_send(target, text, *, dry_run=False, cfg=None, allow_non_whitelist=False, foreground=False):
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

    def fake_send(target, text, *, dry_run=False, cfg=None, allow_non_whitelist=False, foreground=False):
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
                {
                    "kind": "image",
                    "text": "[图片]",
                    "timestamp": int(time.time()),
                    "local_id": 1,
                    "sender": "我",
                },
                {
                    "kind": "image",
                    "text": "[图片]",
                    "timestamp": int(time.time()),
                    "local_id": 2,
                    "sender": "我",
                },
            ]
        },
    )
    result = send.send_image("好友备注A", paths)
    assert result["verified"] is True
    assert len(result["matched_messages"]) == 2


def test_send_image_accepts_file_kind_when_filename_matches(monkeypatch, tmp_path):
    source = tmp_path / "tiny.png"
    source.write_bytes(b"x")
    monkeypatch.setattr(
        backend,
        "send_image",
        lambda target, images, **kwargs: {
            "sent": True,
            "verified": None,
            "started_at": int(time.time()),
            "target": target,
            "files": [str(path) for path in images],
        },
    )
    monkeypatch.setattr(
        db,
        "messages",
        lambda target, **kwargs: {
            "messages": [
                {
                    "kind": "file",
                    "text": "tiny.png",
                    "timestamp": int(time.time()),
                    "local_id": 96,
                    "time": "now",
                    "sender": "我",
                    "file_ext": "png",
                }
            ]
        },
    )
    result = send.send_image("好友备注A", [source])
    assert result["verified"] is True
    assert result["matched_messages"][0]["local_id"] == 96


def test_image_verification_rejects_unrelated_file_kind(monkeypatch):
    class FakeClock:
        def __init__(self):
            self.now = 1000.0

        def time(self):
            return self.now

        def sleep(self, seconds):
            self.now += seconds

    monkeypatch.setattr(send, "time", FakeClock())
    monkeypatch.setattr(
        db,
        "messages",
        lambda target, **kwargs: {
            "messages": [
                {
                    "kind": "file",
                    "text": "other.png",
                    "timestamp": 1000,
                    "local_id": 1,
                    "time": "now",
                    "sender": "我",
                    "file_ext": "png",
                }
            ]
        },
    )
    result = send._db_verify(
        "好友备注A",
        kinds={"image", "file"},
        filenames={"tiny.png"},
        require_image_ext=True,
        started_at=1000,
        wait_seconds=1.0,
    )
    assert result["verified"] is False


def test_verification_rejects_incoming_same_text(monkeypatch):
    class FakeClock:
        def __init__(self):
            self.now = 1000.0

        def time(self):
            return self.now

        def sleep(self, seconds):
            self.now += seconds

    monkeypatch.setattr(send, "time", FakeClock())
    monkeypatch.setattr(
        db,
        "messages",
        lambda target, **kwargs: {
            "account": "wxid_me",
            "messages": [
                {
                    "kind": "text",
                    "text": "hello",
                    "timestamp": 1000,
                    "local_id": 1,
                    "sender": "'K",
                    "sender_username": "wxid_k",
                }
            ],
        },
    )
    result = send._db_verify(
        "好友备注A",
        kind="text",
        filename="hello",
        started_at=1000,
        wait_seconds=1.0,
    )
    assert result["verified"] is False


def test_verification_accepts_outgoing_sender_username(monkeypatch):
    class FakeClock:
        def __init__(self):
            self.now = 1000.0

        def time(self):
            return self.now

        def sleep(self, seconds):
            self.now += seconds

    monkeypatch.setattr(send, "time", FakeClock())
    monkeypatch.setattr(
        db,
        "messages",
        lambda target, **kwargs: {
            "account": "wxid_me",
            "messages": [
                {
                    "kind": "text",
                    "text": "hello",
                    "timestamp": 1000,
                    "local_id": 2,
                    "sender": "我的昵称",
                    "sender_username": "wxid_me",
                }
            ],
        },
    )
    result = send._db_verify(
        "好友备注A",
        kind="text",
        filename="hello",
        started_at=1000,
        wait_seconds=1.0,
    )
    assert result["verified"] is True
    assert result["matched_messages"][0]["local_id"] == 2


def test_image_verification_rejects_file_without_image_ext(monkeypatch):
    class FakeClock:
        def __init__(self):
            self.now = 1000.0

        def time(self):
            return self.now

        def sleep(self, seconds):
            self.now += seconds

    monkeypatch.setattr(send, "time", FakeClock())
    monkeypatch.setattr(
        db,
        "messages",
        lambda target, **kwargs: {
            "messages": [
                {
                    "kind": "file",
                    "text": "tiny.png",
                    "file_ext": "txt",
                    "timestamp": 1000,
                    "local_id": 1,
                    "sender": "我",
                }
            ],
        },
    )
    result = send._db_verify(
        "好友备注A",
        kinds={"image", "file"},
        filenames={"tiny.png"},
        require_image_ext=True,
        started_at=1000,
        wait_seconds=1.0,
    )
    assert result["verified"] is False


def test_image_verification_rejects_incoming_same_filename(monkeypatch):
    class FakeClock:
        def __init__(self):
            self.now = 1000.0

        def time(self):
            return self.now

        def sleep(self, seconds):
            self.now += seconds

    monkeypatch.setattr(send, "time", FakeClock())
    monkeypatch.setattr(
        db,
        "messages",
        lambda target, **kwargs: {
            "account": "wxid_me",
            "messages": [
                {
                    "kind": "file",
                    "text": "tiny.png",
                    "file_ext": "png",
                    "timestamp": 1000,
                    "local_id": 1,
                    "sender": "'K",
                    "sender_username": "wxid_k",
                }
            ],
        },
    )
    result = send._db_verify(
        "好友备注A",
        kinds={"image", "file"},
        filenames={"tiny.png"},
        require_image_ext=True,
        started_at=1000,
        wait_seconds=1.0,
    )
    assert result["verified"] is False


def test_reply_draft_with_text_never_sends(monkeypatch):
    monkeypatch.setattr(backend, "assert_sendable", lambda target, cfg, **kwargs: None)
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
    monkeypatch.setattr(backend, "assert_sendable", lambda target, cfg, **kwargs: None)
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
    monkeypatch.setattr(backend, "assert_sendable", lambda target, cfg, **kwargs: None)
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
    monkeypatch.setattr(backend, "assert_sendable", lambda target, cfg, **kwargs: None)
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
    monkeypatch.setattr(backend, "assert_sendable", lambda target, cfg, **kwargs: None)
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


def test_reply_auto_passes_allow_non_whitelist(monkeypatch):
    seen = {}

    def fake_assert(target, cfg, **kwargs):
        seen["assert"] = kwargs.get("allow_non_whitelist")

    def fake_send(target, text, **kwargs):
        seen["send"] = kwargs.get("allow_non_whitelist")
        return {"sent": True, "verified": True}

    monkeypatch.setattr(backend, "assert_sendable", fake_assert)
    monkeypatch.setattr(backend, "load_config", lambda: _cfg())
    monkeypatch.setattr(backend, "open_contact", lambda target: {"active_title": target})
    monkeypatch.setattr(
        backend,
        "snapshot",
        lambda: {"active_title": "'K", "pending": {"combined": "在吗"}},
    )
    monkeypatch.setattr(
        backend,
        "generate_reply",
        lambda sender, message: {"reply": "在的", "elapsed_ms": 1.0},
    )
    monkeypatch.setattr(backend, "send_text", fake_send)

    result = reply.auto("'K", allow_non_whitelist=True)
    assert result["sent"] is True
    assert seen == {"assert": True, "send": True}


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
