"""Adapter over the real WeChat-AI-AutoReply implementation.

This is the ONLY module allowed to import the upstream bot modules. Everything
else in the harness talks to this adapter, which keeps the CLI testable and
lets us enforce stricter safety rules than the upstream defaults.

Upstream files stay untouched and read-only.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import unicodedata
from contextlib import contextmanager
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class BackendError(RuntimeError):
    """Base error raised by the adapter."""

    code = "internal_error"
    exit_code = 1


class WeChatNotFound(BackendError):
    code = "wechat_not_found"
    exit_code = 3


class TargetMismatch(BackendError):
    code = "target_mismatch"
    exit_code = 2


class ConfigMissing(BackendError):
    code = "config_missing"
    exit_code = 4


class ConfigInvalid(BackendError):
    code = "config_invalid"
    exit_code = 4


class ApiError(BackendError):
    code = "api_error"
    exit_code = 4


class SendFailed(BackendError):
    code = "send_failed"
    exit_code = 1


class Unsupported(BackendError):
    code = "unsupported"
    exit_code = 1


class BackgroundUnavailable(BackendError):
    """UIA/PostMessage background input is unavailable for this send."""

    code = "background_unavailable"
    exit_code = 1

    def __init__(self, message: str, *, hint: str | None = None) -> None:
        super().__init__(message)
        self.hint = hint


class WindowNotReadable(BackendError):
    """WeChat exists but is minimized or parked far off-screen."""

    code = "wechat_not_readable"
    exit_code = 3


_LOCK = threading.RLock()
_BOT: Any = None
_KB: Any = None
_MV: Any = None
_HOME: Path | None = None
_UIA_READY = False


def _enable_dpi_awareness() -> None:
    """Keep GetWindowRect/GetSystemMetrics in the same physical pixel space."""
    if os.name != "nt":
        return
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        return
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


_enable_dpi_awareness()


def _upstream_dir() -> Path:
    """Locate the upstream project root (the folder that holds the bot files)."""
    env = os.environ.get("WECHAT_AUTOREPLY_HOME")
    if env:
        candidate = Path(env).expanduser().resolve()
        if (candidate / "wechat_ai_bot_dev.py").is_file():
            return candidate
    # agent-harness/cli_anything/wechat/utils -> project root is 4 levels up
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "wechat_ai_bot_dev.py").is_file():
            return parent
    raise ConfigMissing(
        "Cannot locate wechat_ai_bot_dev.py. Set WECHAT_AUTOREPLY_HOME to the "
        "WeChat-AI-AutoReply project folder."
    )


def upstream_home() -> Path:
    """Return the upstream project folder currently in use."""
    if _HOME is not None:
        return _HOME
    return _upstream_dir()


def set_home(path: str | Path | None) -> Path:
    """Point the adapter at a specific upstream installation."""
    global _HOME, _BOT
    if path is None:
        _HOME = None
        return upstream_home()
    resolved = Path(path).expanduser().resolve()
    if not (resolved / "wechat_ai_bot_dev.py").is_file():
        raise ConfigMissing(f"{resolved} does not contain wechat_ai_bot_dev.py")
    _HOME = resolved
    _BOT = None
    return resolved


def bot() -> Any:
    """Import the upstream bot module lazily and bind it to the active home."""
    global _BOT
    with _LOCK:
        if _BOT is not None:
            return _BOT
        home = upstream_home()
        if str(home) not in sys.path:
            sys.path.insert(0, str(home))
        try:
            import wechat_ai_bot_dev as module
        except ModuleNotFoundError as exc:
            raise Unsupported(
                f"Missing Python dependency '{exc.name}'. Install requirements in the upstream .venv."
            ) from exc
        except Exception as exc:  # pragma: no cover - environment specific
            raise Unsupported(f"Cannot import wechat_ai_bot_dev: {exc}") from exc
        module.CONFIG_FILE = str(home / "wechat_config_dev.json")
        module.PID_FILE = str(home / "wechat_bot_dev.pid")
        module.LOG_FILE = str(home / "wechat_bot_dev.log")
        module.CONVO_MAP_FILE = str(home / "wechat_convo_map.json")
        _install_stderr_logger(module)
        _BOT = module
        return _BOT


def _install_stderr_logger(module: Any) -> None:
    """Keep machine-readable stdout clean.

    Upstream ``log()`` prints calibration lines to stdout, which corrupts the
    CLI's one-line JSON contract. Route console output to stderr while keeping
    the daemon log file behavior.
    """

    def cli_log(msg: Any) -> None:
        timestamp = time.strftime("[%Y-%m-%d %H:%M:%S]")
        line = f"{timestamp} {msg}"
        try:
            print(line, file=sys.stderr, flush=True)
        except Exception:
            pass
        try:
            with open(module.LOG_FILE, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except Exception:
            pass

    module.log = cli_log


def kb_module() -> Any:
    """Import the upstream knowledge base module lazily."""
    global _KB
    with _LOCK:
        if _KB is not None:
            return _KB
        home = upstream_home()
        if str(home) not in sys.path:
            sys.path.insert(0, str(home))
        try:
            import knowledge_base as module
        except Exception as exc:  # pragma: no cover
            raise Unsupported(f"Knowledge base module unavailable: {exc}") from exc
        _KB = module
        return _KB


def mv_module() -> Any:
    """Import the upstream multimodal module lazily."""
    global _MV
    with _LOCK:
        if _MV is not None:
            return _MV
        home = upstream_home()
        if str(home) not in sys.path:
            sys.path.insert(0, str(home))
        try:
            import media_vision as module
        except Exception as exc:  # pragma: no cover
            raise Unsupported(f"Media vision module unavailable: {exc}") from exc
        _MV = module
        return _MV


# ---------------------------------------------------------------------------
# Paths and config
# ---------------------------------------------------------------------------
def config_path() -> Path:
    return upstream_home() / "wechat_config_dev.json"


def log_path() -> Path:
    return upstream_home() / "wechat_bot_dev.log"


def pid_path() -> Path:
    return upstream_home() / "wechat_bot_dev.pid"


_REDACT_KEYS = {"api_key", "key", "token", "secret", "password", "authorization"}


def redact(value: Any) -> Any:
    """Recursively mask credential-looking fields."""
    if isinstance(value, dict):
        return {
            k: ("[REDACTED]" if str(k).lower() in _REDACT_KEYS and v else redact(v))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [redact(v) for v in value]
    return value


def load_config() -> dict[str, Any]:
    path = config_path()
    if not path.is_file():
        raise ConfigMissing(
            f"Missing {path.name}. Copy wechat_config.example.json to "
            f"{path.name} and fill in api_key/whitelist."
        )
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ConfigMissing(f"{path.name} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigMissing(f"{path.name} must contain a JSON object")
    return data


def save_config(data: dict[str, Any]) -> Path:
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=4), encoding="utf-8")
    os.replace(tmp, path)
    return path


def init_config(overwrite: bool = False) -> dict[str, Any]:
    """Create wechat_config_dev.json from the shipped example, safely."""
    target = config_path()
    backup = None
    if target.is_file() and not overwrite:
        raise ConfigMissing(
            f"{target.name} already exists. Pass --force to overwrite it."
        )
    if target.is_file() and overwrite:
        backup_path = target.with_name(f"{target.name}.bak-{time.strftime('%Y%m%d-%H%M%S')}")
        os.replace(target, backup_path)
        backup = str(backup_path)
    example = upstream_home() / "wechat_config.example.json"
    if not example.is_file():
        raise ConfigMissing(f"Missing template {example.name}")
    data = json.loads(example.read_text(encoding="utf-8"))
    data.setdefault("openai_api", {})["api_key"] = ""
    data["whitelist_mode"] = True
    data["whitelist"] = []
    data["enable_image_vision"] = False
    data["enable_voice_to_text"] = False
    kb_cfg = data.get("knowledge_base")
    if isinstance(kb_cfg, dict):
        kb_cfg["enabled"] = False
    saved = save_config(data)
    return {"path": str(saved), "created": True, "backup": backup, "whitelist_mode": True}


def config_has_key(cfg: dict[str, Any] | None = None) -> bool:
    cfg = cfg if cfg is not None else load_config()
    oa = cfg.get("openai_api") or {}
    return bool((cfg.get("api_key") or oa.get("api_key") or "").strip())


# ---------------------------------------------------------------------------
# Window, capture, layout
# ---------------------------------------------------------------------------
@dataclass
class WindowInfo:
    hwnd: int
    version: int
    width: int
    height: int
    left: int
    top: int
    dpi_scale: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "hwnd": self.hwnd,
            "version": self.version,
            "width": self.width,
            "height": self.height,
            "left": self.left,
            "top": self.top,
            "dpi_scale": self.dpi_scale,
        }


def _real_main_window() -> int | None:
    """Pick the visible WeChat chat window, never a tiny helper window."""
    module = bot()
    candidates: list[tuple[int, int, bool]] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def enum_proc(hwnd: int, _lparam: int) -> bool:
        try:
            length = int(module.user32.GetWindowTextLengthW(hwnd))
            if length <= 0:
                return True
            title = ctypes.create_unicode_buffer(length + 1)
            module.user32.GetWindowTextW(hwnd, title, length + 1)
            if title.value.strip() != "微信":
                return True
            class_name = ctypes.create_unicode_buffer(256)
            module.user32.GetClassNameW(hwnd, class_name, 256)
            if class_name.value != "Qt51514QWindowIcon":
                return True
            if not module.user32.IsWindowVisible(hwnd):
                return True
            rect = wintypes.RECT()
            module.user32.GetWindowRect(hwnd, ctypes.byref(rect))
            width = max(1, int(rect.right - rect.left))
            height = max(1, int(rect.bottom - rect.top))
            has_render_child = bool(
                module.user32.FindWindowExW(
                    hwnd, None, "MMUIRenderSubWindowHW", None
                )
            )
            candidates.append((width * height, int(hwnd), has_render_child))
        except Exception:
            pass
        return True

    try:
        module.user32.EnumWindows(enum_proc, 0)
    except Exception:
        return None
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[2], item[0]), reverse=True)
    return candidates[0][1]


def require_window() -> int:
    """Return the WeChat HWND or raise WeChatNotFound."""
    real = _real_main_window()
    if real:
        return real
    module = bot()
    try:
        hwnd, _version = module.get_wechat_hwnd()
    except Exception as exc:
        raise WeChatNotFound(f"Window enumeration failed: {exc}") from exc
    if not hwnd:
        raise WeChatNotFound("WeChat main window not found. Open and log in to WeChat first.")
    return int(hwnd)


def window_state(hwnd: int) -> dict[str, Any]:
    """Describe whether a window can actually be captured and OCR'd."""
    module = bot()
    rect = module.wintypes.RECT()
    module.user32.GetWindowRect(hwnd, module.ctypes.byref(rect))
    width = int(rect.right - rect.left)
    height = int(rect.bottom - rect.top)
    visible = bool(module.user32.IsWindowVisible(hwnd))
    iconic = bool(module.user32.IsIconic(hwnd))
    bounds = _virtual_screen_bounds()
    if bounds:
        vx, vy, vw, vh = bounds
        offscreen = (
            int(rect.left) <= -1000
            or int(rect.top) <= -1000
            or int(rect.left) >= vx + vw
            or int(rect.top) >= vy + vh
        )
    else:
        offscreen = int(rect.left) <= -1000 or int(rect.top) <= -1000
    unreadable_offscreen = int(rect.left) < -10000 or int(rect.top) < -10000
    readable = (
        visible
        and not iconic
        and not unreadable_offscreen
        and width >= 320
        and height >= 240
    )
    return {
        "hwnd": int(hwnd),
        "visible": visible,
        "minimized": iconic,
        "offscreen": offscreen,
        "unreadable_offscreen": unreadable_offscreen,
        "width": width,
        "height": height,
        "left": int(rect.left),
        "top": int(rect.top),
        "readable": readable,
    }


def _virtual_screen_bounds() -> tuple[int, int, int, int] | None:
    """Return the virtual screen bounds for all monitors, if available."""
    module = bot()
    try:
        vx = int(module.user32.GetSystemMetrics(76))
        vy = int(module.user32.GetSystemMetrics(77))
        vw = int(module.user32.GetSystemMetrics(78))
        vh = int(module.user32.GetSystemMetrics(79))
    except Exception:
        return None
    if vw <= 0 or vh <= 0:
        return None
    return vx, vy, vw, vh


def _restore_user_foreground(module: Any, previous_hwnd: int | None, hwnd: int) -> bool:
    """Give keyboard focus back to the window that had it before WeChat work."""
    previous = int(previous_hwnd or 0)
    wechat = int(hwnd)
    if previous == wechat:
        return True
    try:
        current = int(module.user32.GetForegroundWindow() or 0)
    except Exception:
        return False
    if current != wechat:
        # The user already moved to another window; never steal focus back.
        return True
    if not previous:
        return False
    try:
        return _force_foreground(module, previous, previous_hwnd=previous)
    except Exception:
        return False


def _restore_foreground_if_wechat(
    module: Any,
    previous_hwnd: int | None,
    main_hwnd: int,
) -> bool:
    """Restore focus only while the foreground still belongs to WeChat."""
    previous = int(previous_hwnd or 0)
    main = int(main_hwnd)
    try:
        current = int(module.user32.GetForegroundWindow() or 0)
    except Exception:
        return False
    if current == previous:
        return True
    if not current:
        return True
    try:
        main_pid = module.wintypes.DWORD()
        module.user32.GetWindowThreadProcessId(
            main, module.ctypes.byref(main_pid)
        )
        current_pid = module.wintypes.DWORD()
        module.user32.GetWindowThreadProcessId(
            current, module.ctypes.byref(current_pid)
        )
    except Exception:
        return False
    if int(current_pid.value) != int(main_pid.value):
        # The user switched to another process; never steal focus back.
        return True
    if not previous:
        return False
    try:
        return _force_foreground(module, previous, previous_hwnd=previous)
    except Exception:
        return False


def _force_foreground(module: Any, hwnd: int, *, previous_hwnd: int | None = None) -> bool:
    """Force a window foreground via AttachThreadInput, without moving the mouse."""
    target = int(hwnd or 0)
    if not target:
        return False
    current = int(module.user32.GetForegroundWindow() or 0)
    current_thread = (
        int(module.user32.GetWindowThreadProcessId(current, None)) if current else 0
    )
    target_thread = int(module.user32.GetWindowThreadProcessId(target, None))
    my_thread = int(module.kernel32.GetCurrentThreadId())
    attached: list[int] = []
    original_foreground = current
    try:
        for tid in (current_thread, target_thread):
            if tid and tid != my_thread and tid not in attached:
                if module.user32.AttachThreadInput(my_thread, tid, True):
                    attached.append(tid)
        module.user32.SetWindowPos(
            target, 0, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0040
        )
        module.user32.BringWindowToTop(target)
        module.user32.SetForegroundWindow(target)
        time.sleep(0.1)
    finally:
        for tid in attached:
            try:
                module.user32.AttachThreadInput(my_thread, tid, False)
            except Exception:
                pass
    final_foreground = int(module.user32.GetForegroundWindow() or 0)
    if final_foreground == target:
        return True
    if previous_hwnd:
        restore = getattr(module, "restore_user_foreground", None)
        if callable(restore):
            try:
                return bool(restore(int(previous_hwnd), target))
            except Exception:
                pass
    return False


def restore_foreground_if_wechat(previous_hwnd: int | None, main_hwnd: int) -> bool:
    """Public focus guard for core adapters after asynchronous verification."""
    return _restore_foreground_if_wechat(bot(), previous_hwnd, main_hwnd)


def restore_window(hwnd: int | None = None) -> dict[str, Any]:
    """Bring a minimized/off-screen WeChat window back to a usable size."""
    module = bot()
    hwnd = hwnd or require_window()
    foreground_before = int(module.user32.GetForegroundWindow() or 0)
    before = window_state(hwnd)
    if before["offscreen"] or not before["readable"]:
        module.user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        time.sleep(0.25)
        saved = _saved_onscreen_rect()
        if saved:
            left, top, width, height = saved
            width = max(400, width)
            height = max(300, height)
        else:
            width = max(1100, min(1600, int(module.user32.GetSystemMetrics(0) * 0.6)))
            height = max(750, min(1200, int(module.user32.GetSystemMetrics(1) * 0.7)))
            left = max(40, (int(module.user32.GetSystemMetrics(0)) - width) // 2)
            top = max(40, (int(module.user32.GetSystemMetrics(1)) - height) // 2)
        module.user32.SetWindowPos(hwnd, 0, left, top, width, height, 0x0040 | 0x0010)
        time.sleep(0.25)
    after = window_state(hwnd)
    foreground_restored = _restore_user_foreground(module, foreground_before, hwnd)
    return {
        "before": before,
        "after": after,
        "restored": after["readable"] and (before["offscreen"] or not before["readable"]),
        "foreground_before": foreground_before,
        "foreground_restored": foreground_restored,
    }


def _saved_onscreen_rect() -> list[int] | None:
    state = _read_window_state()
    value = state.get("onscreen_rect")
    if (
        isinstance(value, list)
        and len(value) == 4
        and all(isinstance(item, (int, float)) for item in value)
    ):
        return [int(item) for item in value]
    try:
        cfg = load_config()
    except BackendError:
        return None
    for key in ("cli_onscreen_rect", "saved_window_rect"):
        value = cfg.get(key)
        if (
            isinstance(value, list)
            and len(value) == 4
            and all(isinstance(item, (int, float)) for item in value)
        ):
            return [int(item) for item in value]
    return None


def _window_state_path() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(base) / "cli-anything-wechat" / "window.json"


def _read_window_state() -> dict[str, Any]:
    path = _window_state_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_window_state(data: dict[str, Any]) -> None:
    path = _window_state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".window.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _save_onscreen_rect(rect: list[int]) -> None:
    state = _read_window_state()
    state["onscreen_rect"] = [int(item) for item in rect]
    _write_window_state(state)


_SHELL_FOREGROUND_CLASSES = {
    "Shell_TrayWnd",
    "Shell_SecondaryTrayWnd",
    "Progman",
    "WorkerW",
    "Windows.UI.Core.CoreWindow",
    "XamlExplorerHostIslandWindow",
}


def _is_user_foreground(module: Any, hwnd: int) -> bool:
    hwnd = int(hwnd or 0)
    if not hwnd:
        return False
    try:
        class_name = ctypes.create_unicode_buffer(256)
        module.user32.GetClassNameW(hwnd, class_name, 256)
    except Exception:
        return True
    return class_name.value not in _SHELL_FOREGROUND_CLASSES


def _remember_user_foreground(hwnd: int, foreground: int) -> None:
    if not foreground or int(foreground) == int(hwnd):
        return
    if not _is_user_foreground(bot(), foreground):
        return
    state = _read_window_state()
    state["user_foreground"] = int(foreground)
    _write_window_state(state)


def _saved_user_foreground() -> int:
    value = _read_window_state().get("user_foreground")
    try:
        return int(value) if int(value or 0) > 0 else 0
    except (TypeError, ValueError):
        return 0


def _foreground_restore_target(module: Any, hwnd: int) -> int:
    current = int(module.user32.GetForegroundWindow() or 0)
    if current and current != int(hwnd) and _is_user_foreground(module, current):
        return current
    saved = _saved_user_foreground()
    if saved and _is_user_foreground(module, saved):
        return saved
    return 0


def default_offscreen() -> bool:
    """Whether window-touching commands should park WeChat off-screen."""
    try:
        cfg = load_config()
    except BackendError:
        return False
    value = cfg.get("cli_default_offscreen", False)
    return bool(value)


def park_offscreen(
    hwnd: int | None = None,
    *,
    restore_to: int | None = None,
) -> dict[str, Any]:
    """Move WeChat to a negative off-screen position without activating it.

    PrintWindow still captures the window there, and ``activate_wechat`` can
    focus it without moving it back onto the desktop.
    """
    module = bot()
    hwnd = hwnd or require_window()
    foreground_before = int(module.user32.GetForegroundWindow() or 0)
    restore_target = int(restore_to or 0)
    if not restore_target or restore_target == int(hwnd):
        restore_target = _foreground_restore_target(module, hwnd)
    before = window_state(hwnd)
    bounds = _virtual_screen_bounds()
    if bounds:
        vx, vy, vw, vh = bounds
        park_left = vx + vw + 20
        park_top = vy + 20
        within_virtual = (
            vx <= before["left"] < vx + vw
            and vy <= before["top"] < vy + vh
        )
    else:
        park_left = -3000
        park_top = -3000
        within_virtual = before["left"] > -1000 and before["top"] > -1000
    if within_virtual:
        try:
            _save_onscreen_rect([
                before["left"],
                before["top"],
                before["width"],
                before["height"],
            ])
        except OSError:
            pass
    if before["minimized"]:
        module.user32.ShowWindow(hwnd, 4)  # SW_SHOWNOACTIVATE
        time.sleep(0.2)
    width = max(1100, int(before["width"]))
    height = max(750, int(before["height"]))
    module.user32.SetWindowPos(
        hwnd,
        0,
        park_left,
        park_top,
        width,
        height,
        0x0004 | 0x0010 | 0x0040,  # NOZORDER | NOACTIVATE | SHOWWINDOW
    )
    time.sleep(0.3)
    after = window_state(hwnd)
    foreground_restored = _restore_user_foreground(module, restore_target, hwnd)
    return {
        "before": before,
        "after": after,
        "parked": after["offscreen"],
        "foreground_before": foreground_before,
        "foreground_restore_target": restore_target,
        "foreground_restored": foreground_restored,
    }


def bring_onscreen(
    hwnd: int | None = None,
    *,
    activate: bool = True,
) -> dict[str, Any]:
    """Restore WeChat to its saved on-screen rectangle.

    ``activate=False`` uses SWP_NOACTIVATE so a background send can put the
    window back without stealing the user's current focus.
    """
    module = bot()
    hwnd = hwnd or require_window()
    before = window_state(hwnd)
    previous_foreground = int(module.user32.GetForegroundWindow() or 0)
    if activate and previous_foreground and previous_foreground != int(hwnd):
        _remember_user_foreground(hwnd, previous_foreground)
    rect = _saved_onscreen_rect() or [100, 100, 1100, 750]
    left, top, width, height = _fit_rect_to_work_area(rect, _primary_work_area())
    flags = 0x0004 | 0x0010 | 0x0040  # NOZORDER | NOACTIVATE | SHOWWINDOW
    activated = False
    if activate:
        module.user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        module.user32.SetWindowPos(hwnd, 0, left, top, width, height, 0x0040 | 0x0010)
        time.sleep(0.1)
        activate_fn = getattr(module, "activate_wechat", None)
        if callable(activate_fn):
            try:
                activated = bool(activate_fn(hwnd))
            except Exception:
                activated = False
        if not activated:
            activated = _force_foreground(module, hwnd)
    else:
        module.user32.SetWindowPos(hwnd, 0, left, top, width, height, flags)
    time.sleep(0.3)
    after = window_state(hwnd)
    return {
        "before": before,
        "after": after,
        "onscreen": after["left"] > -1000,
        "activated": activated,
        "previous_foreground": previous_foreground,
    }


def _primary_work_area() -> tuple[int, int, int, int]:
    """Return the primary monitor work area as (left, top, width, height)."""
    module = bot()
    rect = wintypes.RECT()
    SPI_GETWORKAREA = 0x0030
    try:
        if module.user32.SystemParametersInfoW(
            SPI_GETWORKAREA, 0, ctypes.byref(rect), 0
        ):
            return (
                int(rect.left),
                int(rect.top),
                int(rect.right - rect.left),
                int(rect.bottom - rect.top),
            )
    except Exception:
        pass
    width = int(module.user32.GetSystemMetrics(0) or 1200)
    height = int(module.user32.GetSystemMetrics(1) or 800)
    return 0, 0, max(800, width), max(600, height)


def _fit_rect_to_work_area(
    rect: list[int],
    work_area: tuple[int, int, int, int],
    default_size: tuple[int, int] = (1200, 800),
) -> list[int]:
    """Keep a saved rect usable when monitors/resolutions changed."""
    left, top, width, height = [int(item) for item in rect]
    wx, wy, ww, wh = [int(item) for item in work_area]
    if width < 400 or height < 300:
        width, height = default_size
    width = min(max(400, width), max(400, ww))
    height = min(max(300, height), max(300, wh))
    overlap_x = max(0, min(left + width, wx + ww) - max(left, wx))
    overlap_y = max(0, min(top + height, wy + wh) - max(top, wy))
    if overlap_x >= 100 and overlap_y >= 100:
        left = max(wx, min(left, wx + ww - width))
        top = max(wy, min(top, wy + wh - height))
        return [left, top, width, height]
    dw = min(default_size[0], ww)
    dh = min(default_size[1], wh)
    return [
        wx + max(0, (ww - dw) // 2),
        wy + max(0, (wh - dh) // 2),
        dw,
        dh,
    ]


def toggle_window(
    hwnd: int | None = None,
    *,
    previous_foreground: int | None = None,
) -> dict[str, Any]:
    """Toggle WeChat between off-screen residency and a usable desktop window."""
    hwnd = hwnd or require_window()
    state = window_state(hwnd)
    if state["minimized"] or state["offscreen"] or not state["readable"]:
        result = bring_onscreen(hwnd, activate=True)
        return {"action": "onscreen", **result}
    result = park_offscreen(hwnd, restore_to=previous_foreground)
    return {"action": "offscreen", **result}


def capture(hwnd: int | None = None) -> tuple[Any, WindowInfo]:
    """Grab the WeChat window off-screen. Returns (PIL.Image, WindowInfo)."""
    module = bot()
    hwnd = hwnd or require_window()
    state = window_state(hwnd)
    if not state["readable"]:
        raise WindowNotReadable(
            "WeChat window is minimized or off-screen "
            f"({state['width']}x{state['height']} at {state['left']},{state['top']}). "
            "Run `cli-anything-wechat app restore` (or restore WeChat manually) first."
        )
    img = None
    rect = None
    scale = 1.0
    blank = False
    for attempt in range(3):
        img, rect, scale = module.grab_wechat_window(hwnd)
        width, height = getattr(img, "size", (0, 0)) if img is not None else (0, 0)
        blank = bool(img is not None and _image_is_blank(img))
        if int(width) > 0 and int(height) > 0 and not blank:
            break
        if attempt < 2:
            time.sleep(0.1)
    if img is None:
        raise WeChatNotFound(
            "WeChat window could not be captured (PrintWindow returned no image after 3 attempts)."
        )
    width, height = img.size
    if int(width) <= 0 or int(height) <= 0:
        raise WeChatNotFound(
            "WeChat window could not be captured (PrintWindow returned an empty image after 3 attempts)."
        )
    if blank:
        raise WeChatNotFound(
            "WeChat window could not be captured (PrintWindow returned an all-black image after 3 attempts)."
        )
    info = WindowInfo(
        hwnd=int(hwnd),
        version=_window_version(hwnd),
        width=int(width),
        height=int(height),
        left=int(getattr(rect, "left", 0)),
        top=int(getattr(rect, "top", 0)),
        dpi_scale=float(scale or 1.0),
    )
    return img, info


def _image_is_blank(img: Any) -> bool:
    """Treat a nearly all-black capture as a failed PrintWindow."""
    try:
        return int(img.convert("L").getextrema()[1]) <= 10
    except Exception:
        return False


def _window_version(hwnd: int) -> int:
    module = bot()
    try:
        _hwnd, ver = module.get_wechat_hwnd()
        return int(ver or 0)
    except Exception:
        return 0


def layout_of(img: Any) -> dict[str, Any]:
    module = bot()
    width, height = img.size
    return module.compute_wechat_layout(width, height, img)


def rois_of(layout: dict[str, Any]) -> dict[str, tuple[int, int, int, int]]:
    return bot().get_wechat_roi_boxes(layout)


def ocr(img: Any, box: tuple[int, int, int, int], max_w: int | None = None) -> list[Any]:
    return bot().ocr_crop_roi(img, box, max_w=max_w)


def image_sha256(img: Any) -> str:
    return hashlib.sha256(img.tobytes()).hexdigest()


def save_png(img: Any, path: str | Path) -> Path:
    target = Path(path).expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    img.save(target, format="PNG")
    return target


# ---------------------------------------------------------------------------
# Strict name matching (CLI safety layer)
# ---------------------------------------------------------------------------
_INVISIBLE = dict.fromkeys(map(ord, "\u200b\u200c\u200d\ufeff\u2060"), None)
_EDGE_PUNCT = re.compile(
    r"^[\s\u3000·•.,，。、;；:：!！?？'\"“”‘’()（）\[\]【】<>《》|/\\_\-~`^*#@$%&+=]+"
    r"|[\s\u3000·•.,，。、;；:：!！?？'\"“”‘’()（）\[\]【】<>《》|/\\_\-~`^*#@$%&+=]+$"
)
_CJK = r"\u3400-\u4dbf\u4e00-\u9fff"
_CJK_SPACE = re.compile(rf"(?<=[{_CJK}])\s+|\s+(?=[{_CJK}])")


def norm_strict(text: Any) -> str:
    """Conservative normalization used for safety-critical comparisons.

    - NFKC + invisible-character removal + casefold.
    - Trim punctuation only at the edges, never inside the name.
    - Remove spaces that touch a CJK character (OCR often splits Chinese names),
      but preserve spaces between Latin words so ``Amy Chen`` != ``AmyChen``.
    - Deliberately does NOT map digits to letters (upstream does), because that
      can turn different names into the same key.
    """
    if text is None:
        return ""
    value = unicodedata.normalize("NFKC", str(text)).translate(_INVISIBLE)
    value = value.casefold()
    value = _EDGE_PUNCT.sub("", value).strip()
    previous = None
    while previous != value:
        previous = value
        value = _CJK_SPACE.sub("", value)
    return re.sub(r"\s+", " ", value).strip()


def names_equal(a: Any, b: Any) -> bool:
    na, nb = norm_strict(a), norm_strict(b)
    return bool(na) and bool(nb) and na == nb


def verify_target(title: Any, target: str) -> bool:
    """Check an OCR'd chat title against an expected contact name.

    Exact equality after :func:`norm_strict`. There is deliberately no
    first-segment fallback: OCR joining ``张三丰`` as ``张三 丰`` must not match
    the whitelist entry ``张三``. Whitespace around CJK characters is already
    folded by the normalizer.
    """
    if not title or not target:
        return False
    return names_equal(title, target)


def is_group(name: str) -> bool:
    try:
        return bool(bot().is_group_chat_name(name))
    except Exception:
        return False


def is_group_strict(name: str) -> bool:
    """Fail-closed group check used by write paths."""
    try:
        return bool(bot().is_group_chat_name(name))
    except Exception as exc:
        raise TargetMismatch(f"Group check failed for '{name}'; refusing to proceed.") from exc


def whitelist_targets(cfg: dict[str, Any]) -> list[str]:
    return [w for w in (cfg.get("whitelist") or []) if isinstance(w, str) and w.strip()]


def is_whitelisted(name: str, cfg: dict[str, Any]) -> bool:
    return any(names_equal(name, w) for w in whitelist_targets(cfg))


def assert_sendable(
    target: str, cfg: dict[str, Any], *, allow_non_whitelist: bool = False
) -> None:
    """Raise TargetMismatch unless the target is a safe, allowed contact."""
    if not str(target or "").strip():
        raise TargetMismatch("Target contact name is empty.")
    if is_group_strict(target):
        raise TargetMismatch(f"Refusing to send: '{target}' looks like a group chat.")
    blacklist = [b for b in (cfg.get("blacklist") or []) if isinstance(b, str) and b.strip()]
    if any(names_equal(target, b) or (norm_strict(b) and norm_strict(b) in norm_strict(target)) for b in blacklist):
        raise TargetMismatch(f"Refusing to send: '{target}' is blacklisted.")
    if (
        cfg.get("whitelist_mode", True)
        and not allow_non_whitelist
        and not is_whitelisted(target, cfg)
    ):
        raise TargetMismatch(f"Refusing to send: '{target}' is not in the whitelist.")


def assert_openable(target: str, cfg: dict[str, Any]) -> None:
    """Gate for read-only chat switching: reject only groups/blacklist/empty.

    Opening a conversation does not send anything, so a contact outside the
    whitelist is still safe to inspect. Sending keeps the stricter gate.
    """
    if not str(target or "").strip():
        raise TargetMismatch("Target contact name is empty.")
    if is_group_strict(target):
        raise TargetMismatch(f"Refusing to open: '{target}' looks like a group chat.")
    blacklist = [b for b in (cfg.get("blacklist") or []) if isinstance(b, str) and b.strip()]
    if any(names_equal(target, b) for b in blacklist):
        raise TargetMismatch(f"Refusing to open: '{target}' is blacklisted.")


# ---------------------------------------------------------------------------
# Reading state
# ---------------------------------------------------------------------------
_TIME_ONLY = re.compile(
    r"^(?:"
    r"\d{1,2}[:：]\d{2}"
    r"|\d{1,2}/\d{1,2}"
    r"|\d{4}-\d{2}-\d{2}"
    r"|(?:昨天|前天|今天|星期[一二三四五六日天])(?:\s*\d{1,2}[:：]\d{2})?"
    r")$"
)


def _is_chrome_text(text: str) -> bool:
    """Filter timestamps/system rows that OCR misclassifies as bubbles."""
    value = (text or "").strip()
    if not value:
        return True
    if _TIME_ONLY.match(value):
        return True
    if "鼠标" in value and "语音" in value and "输入" in value:
        return True
    if value in {"语音输入文字", "长按说话", "按住说话", "按住鼠标 语音输入文字"}:
        return True
    return value in {"查看更多消息", "重新编辑", "发送", "以下为新消息"}


def active_title(img: Any, layout: dict[str, Any], rois: dict[str, Any] | None = None) -> str:
    rois = rois or rois_of(layout)
    lines = ocr(img, rois["header"], max_w=1000)
    try:
        return bot().extract_active_chat_title(lines, layout) or ""
    except Exception:
        return ""


def sidebar_entries(img: Any, layout: dict[str, Any], rois: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Return conversation rows with a red-badge flag.

    WeChat renders each conversation as two lines: the contact name on top and a
    one-line message preview below. Grouping by row height (~28-60px apart)
    keeps the preview from being mistaken for another contact.
    """
    module = bot()
    rois = rois or rois_of(layout)
    lines = ocr(img, rois["sidebar"], max_w=800)
    arr = _as_array(img)
    sidebar_w = int(layout["sidebar_w"])
    chat_start_x = int(layout["chat_start_x"])
    header_h = int(layout["header_h"])
    total_h = int(layout["total_h_px"])
    text_left = sidebar_w + 60
    raw_rows: list[dict[str, Any]] = []
    for box, text, _score in lines or []:
        clean = str(text or "").strip()
        if not clean:
            continue
        cx = (box[0][0] + box[1][0]) / 2.0
        cy = (box[0][1] + box[2][1]) / 2.0
        if not (sidebar_w <= cx <= chat_start_x and (header_h + 5) <= cy <= (total_h - 20)):
            continue
        if min(pt[0] for pt in box) < text_left:
            # avatar badge numbers ("5") sit left of the text column
            continue
        raw_rows.append({"cy": cy, "text": clean, "box": box})
    raw_rows.sort(key=lambda row: row["cy"])

    if not raw_rows:
        return []
    # Within one conversation, name and preview are ~26px apart; the next
    # conversation starts ~55px later. Split at 40px.
    tolerance = 40.0

    groups: list[list[dict[str, Any]]] = []
    for row in raw_rows:
        if groups and (row["cy"] - groups[-1][0]["cy"]) <= tolerance:
            groups[-1].append(row)
        else:
            groups.append([row])

    entries: list[dict[str, Any]] = []
    for group in groups:
        text_rows = [item for item in group if not _TIME_ONLY.match(item["text"])]
        if not text_rows:
            continue
        head = text_rows[0]
        preview = " ".join(item["text"] for item in text_rows[1:])
        time_label = next((item["text"] for item in group if _TIME_ONLY.match(item["text"])), "")
        label = re.sub(r"^\d{1,2}(?=[^\d])", "", head["text"]).strip()
        if not label:
            continue
        try:
            badge = bool(module.has_red_badge_by_text_anchor(arr, head["box"], layout))
        except Exception:
            badge = False
        entries.append(
            {
                "name": label,
                "preview": preview,
                "time": time_label,
                "raw": head["text"],
                "y": round(float(head["cy"]), 1),
                "x": round(float((head["box"][0][0] + head["box"][1][0]) / 2.0), 1),
                "unread": badge,
                "is_group": is_group(label),
            }
        )
    entries.sort(key=lambda item: item["y"])
    return entries


def _parse_chat(img: Any, layout: dict[str, Any], rois: dict[str, Any] | None = None) -> list[Any]:
    module = bot()
    rois = rois or rois_of(layout)
    lines = ocr(img, rois["chat"], max_w=1280)
    return module.parse_chat_bubbles_chromatic(lines, img, layout, [], skip_voice_duration=False)


def _bubble_dicts(parsed: list[Any]) -> list[dict[str, Any]]:
    me = _self_name()
    result: list[dict[str, Any]] = []
    for item in parsed or []:
        text = str(item.get("text") or "").strip()
        if _is_chrome_text(text):
            continue
        if me and norm_strict(text) == norm_strict(me):
            # group chats render the sender's own name above their bubble
            continue
        result.append(
            {
                "role": "them" if item.get("is_incoming") else "me",
                "text": text,
                "first_y": round(float(item.get("first_y", 0)), 1),
                "last_y": round(float(item.get("last_y", 0)), 1),
            }
        )
    return result


def bubbles(img: Any, layout: dict[str, Any], rois: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    return _bubble_dicts(_parse_chat(img, layout, rois))


def _self_name() -> str:
    """Return the logged-in account nickname, used to drop self name labels."""
    cached = getattr(_self_name, "_cache", None)
    if cached is not None:
        return cached
    name = ""
    try:
        cfg = load_config()
        name = str(cfg.get("self_name") or "").strip()
    except Exception:
        name = ""
    _self_name._cache = name  # type: ignore[attr-defined]
    return name


def _pending_from_parsed(parsed: list[Any]) -> dict[str, Any]:
    module = bot()
    pending_bubbles, combined = module.extract_pending_incoming_messages(parsed)
    me = _self_name()
    items = []
    for item in pending_bubbles or []:
        text = str(item.get("text") or "").strip()
        if _is_chrome_text(text):
            continue
        if me and norm_strict(text) == norm_strict(me):
            continue
        items.append({"text": text, "last_y": round(float(item.get("last_y", 0)), 1)})
    cleaned = "，".join(entry["text"] for entry in items if entry["text"])
    return {"items": items, "count": len(items), "combined": cleaned}


def pending(img: Any, layout: dict[str, Any], rois: dict[str, Any] | None = None) -> dict[str, Any]:
    return _pending_from_parsed(_parse_chat(img, layout, rois))


def snapshot() -> dict[str, Any]:
    """One capture + layout + three-track OCR, returned as structured data."""
    started = time.perf_counter()
    img, info = capture()
    layout = layout_of(img)
    rois = rois_of(layout)
    title = active_title(img, layout, rois)
    entries = sidebar_entries(img, layout, rois)
    parsed = _parse_chat(img, layout, rois)
    bubble_list = _bubble_dicts(parsed)
    pending_info = _pending_from_parsed(parsed)
    warnings: list[str] = []
    if not title:
        warnings.append(
            "No chat is selected. Open a conversation first (contacts open <name>) "
            "so the header, layout and messages can be read."
        )
    if info.width < 900:
        warnings.append(
            f"Window is only {info.width}px wide; OCR may truncate message text. "
            "Resize WeChat to about 1100x750 for reliable reads."
        )
    return {
        "window": info.as_dict(),
        "layout": {k: layout[k] for k in ("sidebar_w", "chat_start_x", "header_h", "input_h")},
        "active_title": title,
        "no_active_chat": not bool(title),
        "bubbles": bubble_list,
        "pending": pending_info,
        "contacts": entries,
        "unread_contacts": [e["name"] for e in entries if e["unread"]],
        "ocr_warning": " ".join(warnings) if warnings else None,
        "warnings": warnings,
        "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
    }


def _as_array(img: Any) -> Any:
    import numpy as np

    return np.array(img)


# ---------------------------------------------------------------------------
# Writing: switch contact and send
# ---------------------------------------------------------------------------
def _find_contact_y(entries: list[dict[str, Any]], target: str) -> float | None:
    for entry in entries:
        if names_equal(entry.get("name"), target) or names_equal(entry.get("raw"), target):
            return float(entry["y"])
    return None


def _open_contact_via_ocr(hwnd: int, target: str) -> dict[str, Any]:
    """Fallback contact switch through the visible OCR sidebar."""
    module = bot()
    img, _info = capture(hwnd)
    layout = layout_of(img)
    rois = rois_of(layout)
    title = active_title(img, layout, rois)
    if title and is_group_strict(title):
        raise TargetMismatch(f"Active chat '{title}' is a group; refusing to switch.")
    if verify_target(title, target):
        return {
            "switched": False,
            "already_active": True,
            "active_title": title,
            "via": "ocr",
        }
    entries = sidebar_entries(img, layout, rois)
    y = _find_contact_y(entries, target)
    if y is None:
        raise TargetMismatch(f"Contact '{target}' was not found in the conversation list.")
    click_x = int(layout["sidebar_w"] + 0.45 * (layout["chat_start_x"] - layout["sidebar_w"]))
    module.post_click_client_point(hwnd, click_x, int(y))
    time.sleep(0.35)
    img2, _info2 = capture(hwnd)
    layout2 = layout_of(img2)
    title2 = active_title(img2, layout2)
    if is_group_strict(title2):
        raise TargetMismatch(f"Active chat '{title2}' is a group; refusing to proceed.")
    if not verify_target(title2, target):
        raise TargetMismatch(
            f"After switching, the active chat is '{title2 or 'unknown'}', not '{target}'."
        )
    return {
        "switched": True,
        "already_active": False,
        "active_title": title2,
        "via": "ocr",
    }


def open_contact(target: str, *, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Switch the active chat to ``target`` without touching the desktop.

    UIA search calls ``ValuePattern.SetValue``, which can briefly focus WeChat.
    It is therefore opt-in via ``allow_transient_focus``; the default path only
    clicks visible sidebar entries with PostMessage.
    """
    cfg = cfg if cfg is not None else load_config()
    assert_openable(target, cfg)
    hwnd = require_window()

    try:
        _auto, edit = _uia_input_control(hwnd)
    except BackgroundUnavailable:
        return _open_contact_via_ocr(hwnd, target)

    title = str(edit.Name or "").strip()
    if title and is_group_strict(title):
        raise TargetMismatch(f"Active chat '{title}' is a group; refusing to switch.")
    if verify_target(title, target):
        return {
            "switched": False,
            "already_active": True,
            "active_title": title,
            "via": "uia",
        }
    if not cfg.get("allow_transient_focus", False):
        return _open_contact_via_ocr(hwnd, target)
    try:
        return _open_contact_via_search(hwnd, target, cfg)
    except BackgroundUnavailable:
        return _open_contact_via_ocr(hwnd, target)


def _restore_clipboard(previous: str | None) -> None:
    if previous:
        try:
            bot().safe_clipboard_copy(previous, retries=2, delay=0.02)
        except Exception:
            pass


class _DROPFILES(ctypes.Structure):
    _fields_ = [
        ("pFiles", wintypes.DWORD),
        ("pt", wintypes.POINT),
        ("fNC", wintypes.BOOL),
        ("fWide", wintypes.BOOL),
    ]


def _file_drop_bytes(paths: list[Path]) -> bytes:
    files = "\0".join(str(path.resolve()) for path in paths) + "\0\0"
    header = _DROPFILES()
    header.pFiles = ctypes.sizeof(_DROPFILES)
    header.fWide = True
    return bytes(header) + files.encode("utf-16-le")


def set_clipboard_files(paths: list[Path]) -> None:
    """Put real file paths on the clipboard as CF_HDROP (WeChat pastes them)."""
    if os.name != "nt":
        raise Unsupported("File clipboard is only supported on Windows.")
    data = _file_drop_bytes(paths)
    kernel32 = ctypes.windll.kernel32
    user32 = ctypes.windll.user32
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
    user32.SetClipboardData.restype = ctypes.c_void_p
    user32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]

    GMEM_MOVEABLE = 0x0002
    CF_HDROP = 15
    handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
    if not handle:
        raise SendFailed("GlobalAlloc failed while staging the file clipboard.")
    try:
        pointer = kernel32.GlobalLock(handle)
        if not pointer:
            raise SendFailed("GlobalLock failed while staging the file clipboard.")
        ctypes.memmove(pointer, data, len(data))
        kernel32.GlobalUnlock(handle)
        if not user32.OpenClipboard(None):
            raise SendFailed("Clipboard is busy; could not stage the file.")
        try:
            user32.EmptyClipboard()
            if not user32.SetClipboardData(CF_HDROP, handle):
                raise SendFailed("SetClipboardData(CF_HDROP) failed.")
            handle = None  # ownership transferred to the clipboard
        finally:
            user32.CloseClipboard()
    finally:
        if handle:
            kernel32.GlobalFree(handle)


def _input_draft_lines(img: Any, layout: dict[str, Any]) -> list[str]:
    input_W, input_H = img.size
    # Scan the text area only. The lower part of input_h holds the icon
    # toolbar, whose glyphs OCR sometimes misreads as draft text ("UV").
    input_roi = (
        int(layout["chat_start_x"] + 20),
        int(input_H - layout["input_h"] * 0.95),
        int(input_W - 25),
        int(input_H - layout["input_h"] * 0.52),
    )
    lines = [
        str(text).strip()
        for _box, text, _score in ocr(img, input_roi, max_w=None)
        if str(text).strip() and not _is_chrome_text(str(text).strip())
    ]
    return [line for line in lines if "鼠标" not in line and "语音输入" not in line]


def _input_draft_via_clipboard(module: Any) -> str:
    """Read the current input-box selection through Ctrl+A/Ctrl+C.

    OCR can miss fast typing; copying the selection gives a reliable answer.
    The caller's clipboard text is restored before returning.
    """
    import pyperclip

    try:
        saved = pyperclip.paste()
    except Exception:
        saved = None
    try:
        pyperclip.copy("")
    except Exception:
        pass
    try:
        module.user32.keybd_event(0x11, 0, 0, 0)
        module.user32.keybd_event(0x41, 0, 0, 0)
        module.user32.keybd_event(0x41, 0, 0x0002, 0)
        module.user32.keybd_event(0x11, 0, 0x0002, 0)
        time.sleep(0.04)
        module.user32.keybd_event(0x11, 0, 0, 0)
        module.user32.keybd_event(0x43, 0, 0, 0)
        module.user32.keybd_event(0x43, 0, 0x0002, 0)
        module.user32.keybd_event(0x11, 0, 0x0002, 0)
        time.sleep(0.08)
        try:
            copied = str(pyperclip.paste() or "").strip()
        except Exception:
            copied = ""
    finally:
        if saved:
            try:
                pyperclip.copy(saved)
            except Exception:
                pass
    if not copied:
        return ""
    if copied in {"按住说话", "语音输入文字", "长按鼠标语音输入"}:
        return ""
    if "鼠标" in copied and "语音" in copied and "输入" in copied:
        return ""
    return copied


def _ensure_uia(auto: Any) -> None:
    global _UIA_READY
    if _UIA_READY:
        return
    try:
        auto.InitializeUIAutomationInCurrentThread()
        auto.SetGlobalSearchTimeout(1.0)
        _UIA_READY = True
    except Exception:
        pass


def _uia_input_control(hwnd: int) -> tuple[Any, Any]:
    """Find the native UIA edit control for the WeChat input box."""
    try:
        import uiautomation as auto
    except Exception as exc:  # pragma: no cover
        raise BackgroundUnavailable(
            "uiautomation is not installed; background sending is unavailable."
        ) from exc
    try:
        _ensure_uia(auto)
        window = auto.ControlFromHandle(hwnd)
        edit = auto.EditControl(searchFromControl=window, AutomationId="chat_input_field")
        if not edit.Exists(1.0, 0.1):
            raise BackgroundUnavailable("WeChat chat_input_field was not found by UIA.")
        return auto, edit
    except BackgroundUnavailable:
        raise
    except Exception as exc:
        raise BackgroundUnavailable(f"UIA lookup failed: {exc}") from exc


def _uia_input_client_point(hwnd: int, edit: Any) -> tuple[int, int]:
    rect = edit.BoundingRectangle
    point = wintypes.POINT(
        int((rect.left + rect.right) / 2),
        int((rect.top + rect.bottom) / 2),
    )
    if not bot().user32.ScreenToClient(hwnd, ctypes.byref(point)):
        raise BackgroundUnavailable("ScreenToClient failed for the input box.")
    return int(point.x), int(point.y)


_SEARCH_WINDOW_TITLES = {"Weixin", "微信"}


def _find_search_window(main_hwnd: int, timeout: float = 2.0) -> int | None:
    """Find the transient WeChat search popup by pid, title, and size."""
    module = bot()
    pid = module.wintypes.DWORD()
    module.user32.GetWindowThreadProcessId(main_hwnd, module.ctypes.byref(pid))
    main_pid = int(pid.value)
    if not main_pid:
        return None
    deadline = time.time() + max(0.1, timeout)
    while time.time() < deadline:
        candidates: list[tuple[int, int]] = []

        def enum_proc(hwnd: int, _lparam: int) -> bool:
            try:
                if int(hwnd) == int(main_hwnd):
                    return True
                if not module.user32.IsWindowVisible(hwnd):
                    return True
                child_pid = module.wintypes.DWORD()
                module.user32.GetWindowThreadProcessId(
                    hwnd, module.ctypes.byref(child_pid)
                )
                if int(child_pid.value) != main_pid:
                    return True
                title_buf = module.ctypes.create_unicode_buffer(256)
                module.user32.GetWindowTextW(hwnd, title_buf, 256)
                if title_buf.value.strip() not in _SEARCH_WINDOW_TITLES:
                    return True
                rect = module.wintypes.RECT()
                module.user32.GetWindowRect(hwnd, module.ctypes.byref(rect))
                width = int(rect.right - rect.left)
                height = int(rect.bottom - rect.top)
                if 200 <= width <= 900 and 100 <= height <= 600:
                    candidates.append((width * height, int(hwnd)))
            except Exception:
                pass
            return True

        try:
            callback = module.WNDENUMPROC(enum_proc)
            module.user32.EnumWindows(callback, 0)
        except Exception:
            return None
        if candidates:
            return max(candidates, key=lambda item: item[0])[1]
        time.sleep(0.05)
    return None


def _close_search_window(module: Any, popup_hwnd: int, main_hwnd: int) -> None:
    """Close only the transient search popup, never the main window."""
    if not popup_hwnd or int(popup_hwnd) == int(main_hwnd):
        return
    try:
        if not module.user32.IsWindow(popup_hwnd):
            return
        module.user32.PostMessageW(popup_hwnd, 0x0100, 0x1B, 0x00010001)
        module.user32.PostMessageW(popup_hwnd, 0x0101, 0x1B, 0xC0010001)
        time.sleep(0.1)
        if module.user32.IsWindow(popup_hwnd):
            module.user32.PostMessageW(popup_hwnd, 0x0010, 0, 0)  # WM_CLOSE
            time.sleep(0.05)
    except Exception:
        pass


def _uia_descendants(control: Any, max_depth: int = 3) -> list[Any]:
    rows: list[Any] = []

    def walk(node: Any, depth: int) -> None:
        if depth > max_depth:
            return
        try:
            children = node.GetChildren() or []
        except Exception:
            return
        for child in children:
            rows.append(child)
            walk(child, depth + 1)

    walk(control, 0)
    return rows


def _wait_for_chat_title(hwnd: int, target: str, timeout: float = 3.0) -> str:
    deadline = time.time() + max(0.1, timeout)
    last_title = ""
    while time.time() < deadline:
        try:
            _auto, edit = _uia_input_control(hwnd)
            last_title = str(edit.Name or "").strip()
            if verify_target(last_title, target):
                return last_title
        except BackgroundUnavailable:
            pass
        time.sleep(0.1)
    return ""


def _open_contact_via_search(
    main_hwnd: int,
    target: str,
    cfg: dict[str, Any],
) -> dict[str, Any]:
    """Open a contact through WeChat's UIA search without focus changes."""
    module = bot()
    assert_openable(target, cfg)
    try:
        import uiautomation as auto
    except Exception as exc:
        raise BackgroundUnavailable(
            "uiautomation is not installed; UIA search is unavailable."
        ) from exc

    foreground_before = int(module.user32.GetForegroundWindow() or 0)
    foreground_restored = False
    result: dict[str, Any] | None = None
    popup_hwnd: int | None = None
    try:
        try:
            window = auto.ControlFromHandle(main_hwnd)
            search_button = auto.ButtonControl(searchFromControl=window, Name="搜索")
            if not search_button.Exists(0, 0):
                raise BackgroundUnavailable(
                    "WeChat search button was not found by UIA."
                )
            click_x, click_y = _uia_input_client_point(main_hwnd, search_button)
            module.post_click_client_point(main_hwnd, click_x, click_y)
        except BackgroundUnavailable:
            raise
        except Exception as exc:
            raise BackgroundUnavailable(
                f"UIA search could not be opened: {exc}"
            ) from exc

        popup_hwnd = _find_search_window(main_hwnd, timeout=2.0)
        if not popup_hwnd:
            raise BackgroundUnavailable("WeChat search window did not appear.")

        try:
            popup = auto.ControlFromHandle(popup_hwnd)
            search_edit = auto.EditControl(searchFromControl=popup, Name="搜索")
            if not search_edit.Exists(0, 0):
                raise BackgroundUnavailable(
                    "WeChat search edit was not found by UIA."
                )
            value_pattern = search_edit.GetValuePattern()
            value_pattern.SetValue(target)

            deadline = time.time() + 3.0
            match = None
            while time.time() < deadline:
                try:
                    search_list = auto.ListControl(
                        searchFromControl=popup, AutomationId="search_list"
                    )
                    if search_list.Exists(0, 0):
                        for child in _uia_descendants(search_list):
                            if (
                                str(getattr(child, "ControlTypeName", ""))
                                != "ListItemControl"
                            ):
                                continue
                            name = str(getattr(child, "Name", "") or "").strip()
                            if name == target:
                                match = child
                                break
                    if match is not None:
                        break
                except Exception:
                    pass
                time.sleep(0.1)
            if match is None:
                raise TargetMismatch(
                    f"Contact '{target}' was not found in WeChat search results."
                )

            item_x, item_y = _uia_input_client_point(popup_hwnd, match)
            module.post_click_client_point(popup_hwnd, item_x, item_y)
            title = _wait_for_chat_title(main_hwnd, target, timeout=3.0)
            if not title:
                raise TargetMismatch(
                    "After opening the search result, chat_input_field is not "
                    f"'{target}'."
                )
            if is_group_strict(title):
                raise TargetMismatch(
                    f"Active chat '{title}' is a group; refusing to proceed."
                )
            result = {
                "switched": True,
                "already_active": False,
                "active_title": title,
                "via": "uia_search",
            }
        except TargetMismatch:
            raise
        except BackgroundUnavailable:
            raise
        except Exception as exc:
            raise BackgroundUnavailable(f"UIA search failed: {exc}") from exc
    finally:
        if popup_hwnd:
            _close_search_window(module, popup_hwnd, main_hwnd)
        try:
            foreground_restored = _restore_foreground_if_wechat(
                module, foreground_before, main_hwnd
            )
        except Exception:
            foreground_restored = False
    assert result is not None
    return {
        **result,
        "foreground_before": foreground_before,
        "foreground_restored": foreground_restored,
    }


def _post_unicode_chars(hwnd: int, text: str) -> None:
    module = bot()
    payload = text.encode("utf-16-le")
    for offset in range(0, len(payload), 2):
        code_unit = int.from_bytes(payload[offset : offset + 2], "little")
        module.user32.PostMessageW(hwnd, 0x0102, code_unit, 0x00000001)
        time.sleep(0.01)


def _post_enter(hwnd: int) -> None:
    module = bot()
    module.user32.PostMessageW(hwnd, 0x0100, 0x0D, 0x001C0001)
    time.sleep(0.05)
    module.user32.PostMessageW(hwnd, 0x0101, 0x0D, 0xC01C0001)


def _send_text_background(
    target: str,
    text: str,
    *,
    dry_run: bool = False,
    cfg: dict[str, Any] | None = None,
    allow_non_whitelist: bool = False,
) -> dict[str, Any]:
    """Send text through UIA + PostMessage without activating WeChat."""
    module = bot()
    cfg = cfg if cfg is not None else load_config()
    assert_sendable(target, cfg, allow_non_whitelist=allow_non_whitelist)
    message = str(text or "").strip()
    if not message:
        raise SendFailed("Refusing to send an empty message.")
    hwnd = require_window()
    foreground_before = int(module.user32.GetForegroundWindow() or 0)
    foreground_after = foreground_before
    foreground_restored = True
    result: dict[str, Any] | None = None
    try:
        state = window_state(hwnd)
        if state["minimized"]:
            raise BackgroundUnavailable(
                "WeChat is minimized; background text sending cannot capture it.",
                hint="Run `cli-anything-wechat app restore` first, or pass --offscreen explicitly.",
            )

        _auto, edit = _uia_input_control(hwnd)
        title = str(edit.Name or "").strip()
        if not verify_target(title, target):
            # Only a real title mismatch is safe to repair by switching chats.
            # UIA lookup failures above must not touch WeChat.
            open_contact(target, cfg=cfg)
            time.sleep(0.35)
            _auto, edit = _uia_input_control(hwnd)
            title = str(edit.Name or "").strip()
            if not verify_target(title, target):
                raise BackgroundUnavailable(
                    f"Active chat is '{title or 'unknown'}', not '{target}'."
                )

        value_pattern = edit.GetValuePattern()
        current = str(value_pattern.Value or "")
        if current.strip():
            raise SendFailed(
                "The WeChat input box already contains text; refusing to append. "
                f"Detected: {current[:120]}"
            )

        if dry_run:
            result = {
                "dry_run": True,
                "would_send": message,
                "active_title": title,
                "background": True,
                "hwnd": hwnd,
            }
        else:
            click_x, click_y = _uia_input_client_point(hwnd, edit)
            module.post_click_client_point(hwnd, click_x, click_y)
            time.sleep(0.15)
            _post_unicode_chars(hwnd, message)
            time.sleep(0.35)
            after_chars = str(value_pattern.Value or "")
            if after_chars.strip() != message:
                raise SendFailed(
                    "Background text injection did not match the intended message. "
                    f"Input now contains: {after_chars[:120]}"
                )
            started_at = int(time.time())
            _post_enter(hwnd)
            time.sleep(0.8)
            if str(value_pattern.Value or "").strip():
                raise SendFailed(
                    "PostMessage Enter did not send the message; the input still contains text. "
                    "Check the chat manually."
                )
            result = {
                "sent": True,
                "verified": None,
                "verification": "pending_db",
                "background": True,
                "retryable": False,
                "target": target,
                "active_title": title,
                "text": message,
                "started_at": started_at,
                "hwnd": hwnd,
            }
    finally:
        try:
            foreground_after = int(module.user32.GetForegroundWindow() or 0)
            foreground_restored = _restore_foreground_if_wechat(
                module, foreground_before, hwnd
            )
        except Exception:
            foreground_restored = False
    assert result is not None
    return {
        **result,
        "foreground_before": foreground_before,
        "foreground_after": foreground_after,
        "foreground_restored": foreground_restored,
    }


@contextmanager
def temporary_offscreen(
    hwnd: int | None = None,
    *,
    restore: bool = False,
    reason: str = "send",
):
    """Park WeChat during a write and restore the user's original window state.

    ``restore`` is kept for backward compatibility but no longer parks the
    window permanently. A CLI send must not leave WeChat hidden, because the
    user must still be able to open and use WeChat normally afterwards.
    """
    module = bot()
    hwnd = hwnd or require_window()
    foreground_before = int(module.user32.GetForegroundWindow() or 0)
    before = window_state(hwnd)
    was_offscreen = bool(before["offscreen"])
    was_minimized = bool(before["minimized"])
    parked = False
    if not was_offscreen and not was_minimized:
        park_offscreen(hwnd)
        parked = True
    body_error = False
    try:
        info: dict[str, Any] = {
            "before": before,
            "restore_requested": bool(restore),
            "reason": reason,
            "parked_for_operation": parked,
            "restore_target": "offscreen" if was_offscreen else "minimized" if was_minimized else "onscreen",
            "foreground_before": foreground_before,
        }
        yield info
    except BaseException:
        body_error = True
        raise
    finally:
        error: str | None = None
        try:
            if was_minimized:
                info["window_restored"] = True
                info["window_restore_target"] = "minimized"
            elif was_offscreen:
                state = window_state(hwnd)
                if not state["offscreen"]:
                    park_offscreen(hwnd)
                info["window_restored"] = True
                info["window_restore_target"] = "offscreen"
            else:
                result = bring_onscreen(hwnd, activate=False)
                info["window_restored"] = bool(result.get("onscreen")) or bool(result.get("after", {}).get("readable"))
                info["window_restore_target"] = "onscreen"
                info["window_after"] = result.get("after")
        except Exception as exc:
            info["window_restored"] = False
            info["window_restore_error"] = str(exc)
            error = str(exc)
        try:
            info["foreground_restored"] = _restore_user_foreground(
                module, foreground_before, hwnd
            )
        except Exception as exc:
            info["foreground_restored"] = False
            info["foreground_restore_error"] = str(exc)
        try:
            info["window_after"] = info.get("window_after") or window_state(hwnd)
        except Exception as exc:
            info["window_after_error"] = str(exc)
            if not body_error:
                error = error or str(exc)
    if error and not body_error:
        raise SendFailed(
            "The send finished but WeChat could not be restored to its original window state. "
            f"Check WeChat manually before retrying: {error}"
        )


@contextmanager
def send_lock(timeout: float = 30.0):
    """Cross-process lock so two agents cannot interleave send sequences."""
    if os.name != "nt":
        yield
        return
    import msvcrt

    lock_path = upstream_home() / "wechat_cli.lock"
    handle = open(lock_path, "a+b")
    if handle.tell() == 0:
        handle.write(b"\0")
        handle.flush()
    deadline = time.time() + max(1.0, timeout)
    acquired = False
    try:
        while time.time() < deadline:
            try:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                acquired = True
                break
            except OSError:
                time.sleep(0.05)
        if not acquired:
            raise SendFailed("Another send is already in progress (lock timeout).")
        yield
    finally:
        if acquired:
            try:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            except Exception:
                pass
        handle.close()


def send_text(
    target: str,
    text: str,
    *,
    dry_run: bool = False,
    cfg: dict[str, Any] | None = None,
    allow_non_whitelist: bool = False,
    foreground: bool = False,
) -> dict[str, Any]:
    """Serialize sends across processes, then run the verified send."""
    with send_lock():
        try:
            return _send_text_background(
                target,
                text,
                dry_run=dry_run,
                cfg=cfg,
                allow_non_whitelist=allow_non_whitelist,
            )
        except BackgroundUnavailable as exc:
            if not foreground:
                hint = getattr(exc, "hint", None) or (
                    "Background text sending is unavailable. The CLI did not focus WeChat or move "
                    "your mouse. Check the active chat and input box, then retry; pass "
                    "--foreground only if you explicitly accept a brief focus change and "
                    "have set allow_foreground_send=true in wechat_config_dev.json."
                )
                error = BackgroundUnavailable(str(exc), hint=hint)
                error.__cause__ = exc
                raise error from exc
            return _send_text_locked(
                target,
                text,
                dry_run=dry_run,
                cfg=cfg,
                allow_non_whitelist=allow_non_whitelist,
                foreground=foreground,
            )


def _send_text_locked(
    target: str,
    text: str,
    *,
    dry_run: bool = False,
    cfg: dict[str, Any] | None = None,
    allow_non_whitelist: bool = False,
    foreground: bool = False,
) -> dict[str, Any]:
    """Send a message to an exact contact, verifying the target at every step."""
    module = bot()
    cfg = cfg if cfg is not None else load_config()
    assert_sendable(target, cfg, allow_non_whitelist=allow_non_whitelist)
    message = str(text or "").strip()
    if not message:
        raise SendFailed("Refusing to send an empty message.")
    if not foreground:
        raise BackgroundUnavailable(
            "Foreground text fallback is disabled unless --foreground is passed.",
            hint="No focus change was attempted. Retry with --foreground only when acceptable.",
        )
    if not cfg.get("allow_foreground_send", False):
        raise SendFailed(
            "Foreground text send is disabled. Set allow_foreground_send=true in "
            "wechat_config_dev.json only if you accept WeChat taking focus."
        )

    hwnd = require_window()
    img, _info = capture(hwnd)
    layout = layout_of(img)
    rois = rois_of(layout)
    title = active_title(img, layout, rois)
    if title and is_group_strict(title):
        raise TargetMismatch(f"Active chat '{title}' is a group; refusing to send.")

    if not verify_target(title, target):
        entries = sidebar_entries(img, layout, rois)
        y = _find_contact_y(entries, target)
        if y is None:
            raise TargetMismatch(f"Contact '{target}' was not found; refusing to send.")
        if dry_run:
            return {
                "dry_run": True,
                "would_switch": True,
                "would_send": message,
                "active_title": title,
            }
        click_x = int(layout["sidebar_w"] + 0.45 * (layout["chat_start_x"] - layout["sidebar_w"]))
        module.post_click_client_point(hwnd, click_x, int(y))
        time.sleep(0.35)
        img, _info = capture(hwnd)
        layout = layout_of(img)
        title = active_title(img, layout)
        if is_group_strict(title):
            raise TargetMismatch(f"Active chat '{title}' is a group; refusing to send.")
        if not verify_target(title, target):
            raise TargetMismatch(
                f"After switching, the active chat is '{title or 'unknown'}', not '{target}'."
            )
    elif dry_run:
        return {
            "dry_run": True,
            "would_switch": False,
            "would_send": message,
            "active_title": title,
        }

    if dry_run:
        return {"dry_run": True, "would_switch": False, "would_send": message, "active_title": title}

    import pyperclip

    try:
        previous_clip = pyperclip.paste()
    except Exception:
        previous_clip = None
    user_foreground = int(module.user32.GetForegroundWindow() or 0)
    foreground_restored = True

    verified = False
    try:
        img_pre, _info_pre = capture(hwnd)
        module.activate_wechat(hwnd)
        time.sleep(0.03)
        if module.user32.GetForegroundWindow() != hwnd:
            raise SendFailed("WeChat did not take foreground focus; keystrokes aborted.")

        input_safe_y = int(layout["total_h_px"] - layout["input_h"] * 0.55)
        input_safe_x = int(layout["chat_start_x"] + 0.40 * (layout["total_w_px"] - layout["chat_start_x"]))
        module.post_click_client_point(hwnd, input_safe_x, input_safe_y)
        time.sleep(0.03)
        if module.user32.GetForegroundWindow() != hwnd:
            raise SendFailed("Focus was lost while clicking the input box; keystrokes aborted.")

        img_input, _info_input = capture(hwnd)
        draft_lines = _input_draft_lines(img_input, layout)
        if draft_lines:
            raise SendFailed(
                "The WeChat input box already contains text; refusing to append. "
                f"Detected: {' | '.join(draft_lines)[:120]}"
            )
        clipboard_draft = _input_draft_via_clipboard(module)
        if clipboard_draft:
            raise SendFailed(
                "The WeChat input box already contains text (clipboard check); refusing to append. "
                f"Detected: {clipboard_draft[:120]}"
            )
        if not module.safe_clipboard_copy(message, retries=3, delay=0.03):
            raise SendFailed("Clipboard is busy; could not stage the message.")
        time.sleep(0.02)

        module.user32.keybd_event(0x11, 0, 0, 0)
        module.user32.keybd_event(0x56, 0, 0, 0)
        time.sleep(0.02)
        module.user32.keybd_event(0x56, 0, 0x0002, 0)
        module.user32.keybd_event(0x11, 0, 0x0002, 0)
        time.sleep(0.04)
        if module.user32.GetForegroundWindow() != hwnd:
            raise SendFailed("Focus was lost after pasting; Enter was not pressed.")
        module.user32.keybd_event(0x0D, 0, 0, 0)
        time.sleep(0.02)
        module.user32.keybd_event(0x0D, 0, 0x0002, 0)
        time.sleep(0.04)
    finally:
        try:
            foreground_restored = _restore_foreground_if_wechat(
                module, user_foreground, hwnd
            )
        except Exception:
            foreground_restored = False
        _restore_clipboard(previous_clip)

    time.sleep(0.35)
    img_post, _info_post = capture(hwnd)
    verdict = module.verify_diff_bubble_success(img_pre, img_post, layout)
    if verdict is True:
        return {
            "sent": True,
            "verified": True,
            "verification": "verified",
            "retryable": False,
            "target": target,
            "active_title": title,
            "text": message,
            "foreground_before": user_foreground,
            "foreground_restored": foreground_restored,
            "hwnd": hwnd,
        }
    if verdict == "UNCERTAIN":
        return {
            "sent": True,
            "verified": False,
            "verification": "unverified",
            "retryable": False,
            "warning": "The bubble could not be compared (capture blocked); do not retry automatically.",
            "target": target,
            "active_title": title,
            "text": message,
            "foreground_before": user_foreground,
            "foreground_restored": foreground_restored,
            "hwnd": hwnd,
        }
    raise SendFailed(
        "No new outgoing bubble was detected after sending; treat this as not sent and "
        "check manually before retrying (automatic retry could duplicate the message)."
    )


_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}


def _send_attachment_locked(
    target: str,
    paths: list[str | Path],
    *,
    dry_run: bool = False,
    cfg: dict[str, Any] | None = None,
    allow_non_whitelist: bool = False,
    foreground: bool = False,
) -> dict[str, Any]:
    """Send files/images by pasting CF_HDROP into the WeChat input box."""
    module = bot()
    cfg = cfg if cfg is not None else load_config()
    assert_sendable(target, cfg, allow_non_whitelist=allow_non_whitelist)
    resolved = [Path(path).expanduser().resolve() for path in paths]
    if not resolved:
        raise SendFailed("No attachment paths were provided.")
    missing = [str(path) for path in resolved if not path.is_file()]
    if missing:
        raise SendFailed(f"Attachment not found: {missing[0]}")
    if not dry_run and not foreground:
        raise BackgroundUnavailable(
            "Attachment sending still requires the legacy foreground input path.",
            hint=(
                "The CLI did not focus WeChat or move your mouse. The attachment remains unsent. "
                "Use send text for background-safe writes, or explicitly opt in with "
                "--foreground plus allow_foreground_send=true when a brief focus change is acceptable."
            ),
        )

    hwnd = require_window()
    img, _info = capture(hwnd)
    layout = layout_of(img)
    rois = rois_of(layout)
    title = active_title(img, layout, rois)
    if title and is_group_strict(title):
        raise TargetMismatch(f"Active chat '{title}' is a group; refusing to send.")

    if not verify_target(title, target):
        entries = sidebar_entries(img, layout, rois)
        y = _find_contact_y(entries, target)
        if y is None:
            raise TargetMismatch(f"Contact '{target}' was not found; refusing to send.")
        if dry_run:
            return {
                "dry_run": True,
                "would_switch": True,
                "would_send_files": [str(path) for path in resolved],
                "active_title": title,
            }
        click_x = int(layout["sidebar_w"] + 0.45 * (layout["chat_start_x"] - layout["sidebar_w"]))
        module.post_click_client_point(hwnd, click_x, int(y))
        time.sleep(0.35)
        img, _info = capture(hwnd)
        layout = layout_of(img)
        title = active_title(img, layout)
        if is_group_strict(title):
            raise TargetMismatch(f"Active chat '{title}' is a group; refusing to send.")
        if not verify_target(title, target):
            raise TargetMismatch(
                f"After switching, the active chat is '{title or 'unknown'}', not '{target}'."
            )
    elif dry_run:
        return {
            "dry_run": True,
            "would_switch": False,
            "would_send_files": [str(path) for path in resolved],
            "active_title": title,
        }

    if dry_run:
        return {
            "dry_run": True,
            "would_switch": False,
            "would_send_files": [str(path) for path in resolved],
            "active_title": title,
        }

    import pyperclip

    try:
        previous_clip = pyperclip.paste()
    except Exception:
        previous_clip = None
    user_foreground = int(module.user32.GetForegroundWindow() or 0)
    started_at = int(time.time())
    foreground_restored = True

    try:
        module.activate_wechat(hwnd)
        time.sleep(0.03)
        if module.user32.GetForegroundWindow() != hwnd:
            raise SendFailed("WeChat did not take foreground focus; attachment cancelled.")

        input_safe_y = int(layout["total_h_px"] - layout["input_h"] * 0.55)
        input_safe_x = int(layout["chat_start_x"] + 0.40 * (layout["total_w_px"] - layout["chat_start_x"]))
        module.post_click_client_point(hwnd, input_safe_x, input_safe_y)
        time.sleep(0.03)
        if module.user32.GetForegroundWindow() != hwnd:
            raise SendFailed("Focus was lost while clicking the input box; attachment cancelled.")

        img_input, _info_input = capture(hwnd)
        draft_lines = _input_draft_lines(img_input, layout)
        if draft_lines:
            raise SendFailed(
                "The WeChat input box already contains text; refusing to append. "
                f"Detected: {' | '.join(draft_lines)[:120]}"
            )

        set_clipboard_files(resolved)
        module.user32.keybd_event(0x11, 0, 0, 0)
        module.user32.keybd_event(0x56, 0, 0, 0)
        time.sleep(0.02)
        module.user32.keybd_event(0x56, 0, 0x0002, 0)
        module.user32.keybd_event(0x11, 0, 0x0002, 0)
        time.sleep(1.2)
        focus_after_paste = int(module.user32.GetForegroundWindow() or 0)
        # The off-screen window may lose foreground during the paste delay.
        # PostMessage Enter still targets WeChat and is a no-op on an empty box.
        typed_text = _input_text_now(hwnd)
        if typed_text.strip():
            raise SendFailed(
                "The input box contains user-typed text; refusing to press Enter. "
                "The attachment was left unsent as a draft; clear it manually."
            )
        _post_enter(hwnd)
        time.sleep(0.04)
    finally:
        try:
            if user_foreground and user_foreground != hwnd:
                foreground_restored = bool(
                    module.restore_user_foreground(user_foreground, hwnd)
                )
            else:
                foreground_restored = True
        except Exception:
            foreground_restored = False
        _restore_clipboard(previous_clip)

    return {
        "sent": True,
        "verified": None,
        "verification": "pending_db",
        "retryable": False,
        "target": target,
        "active_title": title,
        "files": [str(path) for path in resolved],
        "started_at": started_at,
        "focus_after_paste": focus_after_paste,
        "attachment_only": True,
        "text_check": "empty",
        "foreground_restored": foreground_restored,
    }


def _active_title_any(hwnd: int) -> str:
    for _attempt in range(3):
        try:
            _auto, edit = _uia_input_control(hwnd)
            return str(edit.Name or "").strip()
        except BackgroundUnavailable:
            time.sleep(0.2)
    img, _info = capture(hwnd)
    layout = layout_of(img)
    return active_title(img, layout, rois_of(layout))


def _input_is_empty(hwnd: int) -> bool:
    try:
        _auto, edit = _uia_input_control(hwnd)
        if str(edit.GetValuePattern().Value or "").strip():
            return False
    except BackgroundUnavailable:
        pass
    img, _info = capture(hwnd)
    layout = layout_of(img)
    return not _input_draft_lines(img, layout)


def _input_text_now(hwnd: int) -> str:
    try:
        _auto, edit = _uia_input_control(hwnd)
        return str(edit.GetValuePattern().Value or "")
    except BackgroundUnavailable:
        img, _info = capture(hwnd)
        layout = layout_of(img)
        return "\n".join(_input_draft_lines(img, layout))


def _find_file_dialog(main_hwnd: int, timeout: float = 3.0) -> int | None:
    module = bot()
    pid = wintypes.DWORD()
    module.user32.GetWindowThreadProcessId(main_hwnd, ctypes.byref(pid))
    target_pid = int(pid.value)
    deadline = time.time() + max(0.2, timeout)
    found: list[int] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def enum_proc(hwnd: int, _lparam: int) -> bool:
        current = wintypes.DWORD()
        module.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(current))
        if int(current.value) != target_pid:
            return True
        class_name = ctypes.create_unicode_buffer(256)
        module.user32.GetClassNameW(hwnd, class_name, 256)
        if class_name.value != "#32770":
            return True
        length = int(module.user32.GetWindowTextLengthW(hwnd))
        title = ctypes.create_unicode_buffer(length + 1)
        module.user32.GetWindowTextW(hwnd, title, length + 1)
        if title.value.strip() == "选择文件":
            found.append(int(hwnd))
            return False
        return True

    while time.time() < deadline:
        found.clear()
        module.user32.EnumWindows(enum_proc, 0)
        if found:
            return found[0]
        time.sleep(0.05)
    return None


def _open_file_dialog(main_hwnd: int) -> int:
    module = bot()
    click_x = click_y = None
    try:
        import uiautomation as auto

        _ensure_uia(auto)
        button = auto.ButtonControl(
            searchFromControl=auto.ControlFromHandle(main_hwnd),
            Name="发送文件",
        )
        if button.Exists(1.0, 0.1):
            click_x, click_y = _uia_input_client_point(main_hwnd, button)
    except Exception:
        click_x = click_y = None
    if click_x is None or click_y is None:
        img, _info = capture(main_hwnd)
        layout = layout_of(img)
        click_x = int(
            layout["chat_start_x"]
            + 0.09 * (layout["total_w_px"] - layout["chat_start_x"])
        )
        click_y = int(layout["total_h_px"] - 55)
    module.post_click_client_point(main_hwnd, click_x, click_y)
    dialog = _find_file_dialog(main_hwnd)
    if not dialog:
        raise BackgroundUnavailable(
            "WeChat file dialog did not appear; the attachment was not sent."
        )
    module.user32.SetWindowPos(
        dialog,
        0,
        -3000,
        -3000,
        960,
        576,
        0x0004 | 0x0010,
    )
    return dialog


def _attach_one_via_dialog(main_hwnd: int, path: Path) -> None:
    module = bot()
    foreground_before = int(module.user32.GetForegroundWindow() or 0)
    dialog = _open_file_dialog(main_hwnd)
    try:
        _restore_foreground_if_wechat(module, foreground_before, main_hwnd)
        import uiautomation as auto

        _ensure_uia(auto)
        root = auto.ControlFromHandle(dialog)
        edit = auto.EditControl(searchFromControl=root, AutomationId="1148")
        if not edit.Exists(1.0, 0.1):
            raise BackgroundUnavailable(
                "WeChat file dialog filename field was not found."
            )
        edit.GetValuePattern().SetValue(str(path))
        time.sleep(0.2)
        _restore_foreground_if_wechat(module, foreground_before, main_hwnd)
        open_button = auto.ButtonControl(searchFromControl=root, Name="打开(O)")
        if not open_button.Exists(1.0, 0.1):
            raise BackgroundUnavailable(
                "WeChat file dialog open button was not found."
            )
        open_button.GetInvokePattern().Invoke()
        deadline = time.time() + 3.0
        while time.time() < deadline and module.user32.IsWindow(dialog):
            time.sleep(0.05)
        if module.user32.IsWindow(dialog):
            module.user32.PostMessageW(dialog, 0x0010, 0, 0)
            raise BackgroundUnavailable(
                "WeChat file dialog did not close after selecting the file."
            )
    finally:
        _restore_foreground_if_wechat(module, foreground_before, main_hwnd)
    time.sleep(0.4)
    _restore_foreground_if_wechat(module, foreground_before, main_hwnd)


def _send_attachment_via_dialog(
    target: str,
    paths: list[str | Path],
    *,
    dry_run: bool = False,
    cfg: dict[str, Any] | None = None,
    allow_non_whitelist: bool = False,
) -> dict[str, Any]:
    """Attach files through WeChat's file dialog without showing the main window."""
    module = bot()
    cfg = cfg if cfg is not None else load_config()
    assert_sendable(target, cfg, allow_non_whitelist=allow_non_whitelist)
    user_foreground = int(module.user32.GetForegroundWindow() or 0)
    resolved = [Path(path).expanduser().resolve() for path in paths]
    if not resolved:
        raise SendFailed("No attachment paths were provided.")
    missing = [str(path) for path in resolved if not path.is_file()]
    if missing:
        raise SendFailed(f"Attachment not found: {missing[0]}")
    hwnd = require_window()
    if not dry_run:
        state = window_state(hwnd)
        if state["minimized"] or not state["offscreen"] or state["left"] < 0:
            park_offscreen(hwnd)
    title = _active_title_any(hwnd)
    if is_group_strict(title):
        raise TargetMismatch(f"Active chat '{title}' is a group; refusing to send.")
    if not verify_target(title, target):
        if dry_run:
            return {
                "dry_run": True,
                "would_switch": True,
                "would_send_files": [str(path) for path in resolved],
                "active_title": title,
                "hidden_dialog": True,
            }
        open_contact(target, cfg=cfg)
        title = _active_title_any(hwnd)
        if not verify_target(title, target):
            raise TargetMismatch(
                f"Active chat is '{title or 'unknown'}', not '{target}'."
            )
    if dry_run:
        return {
            "dry_run": True,
            "would_switch": False,
            "would_send_files": [str(path) for path in resolved],
            "active_title": title,
            "hidden_dialog": True,
        }
    if not _input_is_empty(hwnd):
        raise SendFailed(
            "The WeChat input box already contains content; refusing to append."
        )
    started_at = int(time.time())
    for path in resolved:
        _attach_one_via_dialog(hwnd, path)
    _restore_foreground_if_wechat(module, user_foreground, hwnd)
    typed_text = _input_text_now(hwnd)
    if typed_text.strip():
        raise SendFailed(
            "The input box contains user-typed text; refusing to press Enter. "
            "The attachment was left unsent as a draft; clear it manually."
        )
    _post_enter(hwnd)
    time.sleep(0.3)
    _restore_foreground_if_wechat(module, user_foreground, hwnd)
    return {
        "sent": True,
        "verified": None,
        "verification": "pending_db",
        "retryable": False,
        "target": target,
        "active_title": title,
        "files": [str(path) for path in resolved],
        "started_at": started_at,
        "hidden_dialog": True,
        "attachment_only": True,
        "text_check": "empty",
        "foreground_restored": True,
    }


def send_attachment(
    target: str,
    paths: list[str | Path],
    *,
    dry_run: bool = False,
    cfg: dict[str, Any] | None = None,
    allow_non_whitelist: bool = False,
    foreground: bool = False,
) -> dict[str, Any]:
    """Send attachments without parking or showing the WeChat window."""
    cfg = cfg if cfg is not None else load_config()
    if foreground:
        if not dry_run and not cfg.get("allow_foreground_send", False):
            raise SendFailed(
                "Foreground attachment send is disabled. Set allow_foreground_send=true "
                "in wechat_config_dev.json only if you accept WeChat taking focus."
            )
        return _send_attachment_locked(
            target,
            paths,
            dry_run=dry_run,
            cfg=cfg,
            allow_non_whitelist=allow_non_whitelist,
            foreground=True,
        )
    return _send_attachment_via_dialog(
        target,
        paths,
        dry_run=dry_run,
        cfg=cfg,
        allow_non_whitelist=allow_non_whitelist,
    )


def send_file(
    target: str,
    path: str | Path,
    *,
    dry_run: bool = False,
    cfg: dict[str, Any] | None = None,
    allow_non_whitelist: bool = False,
    foreground: bool = False,
) -> dict[str, Any]:
    with send_lock():
        return send_attachment(
            target,
            [path],
            dry_run=dry_run,
            cfg=cfg,
            allow_non_whitelist=allow_non_whitelist,
            foreground=foreground,
        )


def send_image(
    target: str,
    paths: list[str | Path],
    *,
    dry_run: bool = False,
    cfg: dict[str, Any] | None = None,
    allow_non_whitelist: bool = False,
    foreground: bool = False,
) -> dict[str, Any]:
    resolved = [Path(path).expanduser().resolve() for path in paths]
    invalid = [str(path) for path in resolved if path.suffix.lower() not in _IMAGE_EXTENSIONS]
    if invalid:
        raise SendFailed(f"Not an image file: {invalid[0]}")
    with send_lock():
        return send_attachment(
            target,
            resolved,
            dry_run=dry_run,
            cfg=cfg,
            allow_non_whitelist=allow_non_whitelist,
            foreground=foreground,
        )


# ---------------------------------------------------------------------------
# AI reply
# ---------------------------------------------------------------------------
def generate_reply(sender: str, message: str, *, images: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    cfg = load_config()
    if not config_has_key(cfg):
        raise ApiError("No API key configured. Set openai_api.api_key in wechat_config_dev.json.")
    module = bot()
    started = time.perf_counter()
    reply = module.generate_ai_reply(sender, message, images=images or [])
    elapsed = round((time.perf_counter() - started) * 1000, 1)
    if not reply:
        raise ApiError("The model returned an empty reply (check API base/model/key).")
    return {"sender": sender, "message": message, "reply": reply, "elapsed_ms": elapsed}


# ---------------------------------------------------------------------------
# Knowledge base
# ---------------------------------------------------------------------------
def _kb_manager() -> Any:
    module = kb_module()
    return module.get_manager()


def kb_list() -> list[dict[str, Any]]:
    docs = _kb_manager().list_documents()
    return [
        {
            "id": d.get("id"),
            "name": d.get("name"),
            "ext": d.get("ext"),
            "enabled": bool(d.get("enabled", True)),
            "char_count": d.get("char_count", 0),
            "chunk_count": d.get("chunk_count", 0),
            "added_at": d.get("added_at"),
        }
        for d in docs
    ]


def kb_add(path: str) -> dict[str, Any]:
    source = Path(path).expanduser().resolve()
    if not source.is_file():
        raise FileNotFoundError(f"File not found: {source}")
    doc = _kb_manager().add_file(str(source))
    return {
        "id": doc.get("id"),
        "name": doc.get("name"),
        "char_count": doc.get("char_count", 0),
        "chunk_count": doc.get("chunk_count", 0),
    }


def kb_search(query: str, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    cfg = cfg if cfg is not None else load_config()
    kb_cfg = cfg.get("knowledge_base") if isinstance(cfg.get("knowledge_base"), dict) else {"enabled": True}
    result = _kb_manager().retrieve(query, kb_cfg)
    return {
        "mode": result.get("mode"),
        "elapsed_ms": result.get("elapsed_ms"),
        "hits": result.get("hits", []),
        "context": result.get("context", ""),
    }


def kb_remove(doc_id: str) -> dict[str, Any]:
    """Delete a knowledge-base document via the recycle bin (never os.remove)."""
    try:
        from send2trash import send2trash
    except Exception as exc:  # pragma: no cover
        raise Unsupported(
            "send2trash is not installed; refusing to delete. Install it with: pip install Send2Trash"
        ) from exc

    manager = _kb_manager()
    manager._load_if_needed()  # noqa: SLF001 - upstream exposes no public loader
    docs = manager._data.get("documents", [])  # noqa: SLF001
    target = next((d for d in docs if d.get("id") == doc_id), None)
    if target is None:
        raise FileNotFoundError(f"Knowledge base document not found: {doc_id}")

    trashed = None
    rel = target.get("stored_path")
    if rel:
        kb_root = Path(manager.kb_dir).resolve()
        files_root = (kb_root / "files").resolve()
        stored = (kb_root / rel).resolve()
        if not (stored == files_root or stored.is_relative_to(files_root)):
            raise Unsupported(
                f"Refusing to delete '{stored}': it is outside the knowledge-base files directory."
            )
        if stored.is_file():
            send2trash(str(stored))
            trashed = str(stored)

    manager._data["documents"] = [d for d in docs if d.get("id") != doc_id]  # noqa: SLF001
    manager._save_atomic()  # noqa: SLF001
    return {"removed": doc_id, "name": target.get("name"), "trashed_file": trashed}


# ---------------------------------------------------------------------------
# Daemon
# ---------------------------------------------------------------------------
def _bot_script() -> Path:
    return upstream_home() / "wechat_ai_bot_dev.py"


def _is_bot_process(proc: Any) -> bool:
    try:
        cmd = " ".join(str(c) for c in (proc.cmdline() or []))
        lowered = cmd.lower()
        name = (proc.name() or "").lower()
        if "wechat_bot_gui" in name or "wechat_bot_gui" in lowered:
            return False
        if name == "wechat_ai_bot_dev.exe":
            return True
        script = str(_bot_script()).lower()
        is_python = name.startswith("python") or "python" in (proc.exe() or "").lower()
        if is_python and script in lowered:
            return True
        try:
            same_cwd = Path(proc.cwd()).resolve() == upstream_home()
        except Exception:
            same_cwd = False
        return is_python and same_cwd and "wechat_ai_bot_dev.py" in lowered
    except Exception:
        return False


def daemon_status() -> dict[str, Any]:
    import psutil

    pid = None
    path = pid_path()
    if path.is_file():
        try:
            pid = int(path.read_text(encoding="utf-8").strip())
        except Exception:
            pid = None
    alive = False
    if pid and psutil.pid_exists(pid):
        try:
            alive = _is_bot_process(psutil.Process(pid))
        except Exception:
            alive = False
    if not alive:
        for proc in psutil.process_iter(["pid", "name", "cmdline"]):
            try:
                candidate = psutil.Process(proc.info["pid"])
                if _is_bot_process(candidate):
                    pid, alive = candidate.pid, True
                    break
            except Exception:
                continue
    return {"running": alive, "pid": pid if alive else None, "log": str(log_path())}


def daemon_start() -> dict[str, Any]:
    state = daemon_status()
    if state["running"]:
        return {**state, "started": False, "already_running": True}
    load_config()
    script = _bot_script()
    if not script.is_file():
        raise ConfigMissing(f"Missing {script}")
    creationflags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
    proc = subprocess.Popen(
        [sys.executable, str(script)],
        cwd=str(upstream_home()),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=creationflags,
    )
    deadline = time.time() + 4.0
    while time.time() < deadline:
        if proc.poll() is not None:
            tail = daemon_logs(limit=12).get("lines", [])
            raise SendFailed(
                f"Daemon exited immediately (code {proc.returncode}). Last log lines: "
                + " | ".join(tail[-4:])
            )
        state = daemon_status()
        if state["running"]:
            return {"started": True, "pid": state.get("pid") or proc.pid, "running": True}
        time.sleep(0.2)
    proc.terminate()
    raise SendFailed("Daemon did not become healthy within 4s; terminated the child process.")


def daemon_stop() -> dict[str, Any]:
    import psutil

    killed: list[int] = []
    errors: list[str] = []
    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            candidate = psutil.Process(proc.info["pid"])
            if candidate.pid != os.getpid() and _is_bot_process(candidate):
                candidate.terminate()
                try:
                    candidate.wait(timeout=3)
                except Exception:
                    candidate.kill()
                killed.append(candidate.pid)
        except Exception as exc:
            errors.append(str(exc))
            continue
    path = pid_path()
    if path.is_file():
        try:
            from send2trash import send2trash

            send2trash(str(path))
        except Exception as exc:
            errors.append(f"pid file not trashed: {exc}")
    return {"stopped": bool(killed), "killed_pids": killed, "errors": errors}


def daemon_logs(limit: int = 80) -> dict[str, Any]:
    path = log_path()
    if not path.is_file():
        return {"path": str(path), "exists": False, "lines": []}
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        raise SendFailed(f"Cannot read log: {exc}") from exc
    return {"path": str(path), "exists": True, "lines": lines[-max(1, int(limit)):]}


# ---------------------------------------------------------------------------
# Doctor
# ---------------------------------------------------------------------------
def doctor() -> dict[str, Any]:
    checks: list[dict[str, Any]] = []

    def record(name: str, ok: bool, detail: Any = None, fatal: bool = False) -> None:
        checks.append({"check": name, "ok": bool(ok), "detail": detail, "fatal": fatal})

    home = upstream_home()
    record("upstream_home", home.is_dir(), str(home), fatal=True)

    hwnd = None
    try:
        hwnd = require_window()
        state = window_state(hwnd)
        record("window", True, state)
        record("window_readable", state["readable"], state, fatal=True)
    except BackendError as exc:
        record("window", False, str(exc), fatal=True)

    img = None
    if hwnd:
        try:
            img, info = capture(hwnd)
            record("capture", True, {"width": info.width, "height": info.height})
        except BackendError as exc:
            record("capture", False, str(exc), fatal=True)

    if img is not None:
        try:
            started = time.perf_counter()
            layout = layout_of(img)
            record(
                "layout",
                True,
                {
                    "sidebar_w": layout["sidebar_w"],
                    "chat_start_x": layout["chat_start_x"],
                    "header_h": layout["header_h"],
                    "input_h": layout["input_h"],
                    "ms": round((time.perf_counter() - started) * 1000, 1),
                },
            )
        except Exception as exc:
            record("layout", False, str(exc), fatal=True)
        try:
            started = time.perf_counter()
            title = active_title(img, layout_of(img))
            record("ocr", bool(title), {"active_title": title, "ms": round((time.perf_counter() - started) * 1000, 1)})
        except Exception as exc:
            record("ocr", False, str(exc), fatal=True)

    api_key_ok = False
    try:
        cfg = load_config()
        record("config", True, {"path": str(config_path()), "whitelist": len(whitelist_targets(cfg))})
        api_key_ok = config_has_key(cfg)
        record("api_key", api_key_ok, "configured" if api_key_ok else "missing")
    except BackendError as exc:
        record("config", False, str(exc), fatal=True)

    try:
        record("knowledge_base", True, {"documents": len(kb_list())})
    except Exception as exc:
        record("knowledge_base", False, str(exc))

    def checks_ok(*names: str) -> bool:
        wanted = set(names)
        seen = {item["check"] for item in checks if item["check"] in wanted}
        return seen == wanted and all(
            item["ok"] for item in checks if item["check"] in wanted
        )

    ready = (
        checks_ok("upstream_home", "window", "window_readable", "capture", "layout", "ocr", "config")
        and all(c["ok"] for c in checks if c["fatal"])
    )
    ready_for_send = bool(ready and api_key_ok)
    ready_for_reply = bool(ready_for_send and checks_ok("knowledge_base"))
    return {
        "home": str(home),
        "checks": checks,
        "ok": ready,
        "ready_for_send": ready_for_send,
        "ready_for_reply": ready_for_reply,
        "gates": {
            "ok": "Core diagnostics passed; does not grant send or reply readiness.",
            "ready_for_send": "Requires core diagnostics, readable window, and a configured API key.",
            "ready_for_reply": "Requires send readiness and a usable knowledge base.",
        },
    }
