"""Global hotkey daemon for the WeChat CLI off-screen toggle."""

from __future__ import annotations

import ctypes
import json
import os
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any

from .utils import wechat_backend as backend


MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
VK_J = 0x4A
HOTKEY_LABEL = "Ctrl+Shift+J"
HOTKEY_ID = 0x5743
WM_HOTKEY = 0x0312
ERROR_ALREADY_EXISTS = 183


def _state_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    path = Path(base) / "cli-anything-wechat"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _log(message: str) -> None:
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}"
    try:
        with (_state_dir() / "hotkey.log").open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass


def _write_pid(extra: dict[str, Any] | None = None) -> None:
    payload = {"pid": os.getpid(), "started_at": time.time()}
    payload.update(extra or {})
    try:
        (_state_dir() / "hotkey.pid").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
    except OSError:
        pass


def main() -> int:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    mutex = kernel32.CreateMutexW(None, False, "Global\\cli-anything-wechat-hotkey")
    if not mutex:
        _log("cannot create mutex")
        return 1
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        _log("already running")
        return 0

    if not user32.RegisterHotKey(None, HOTKEY_ID, MOD_CONTROL | MOD_SHIFT, VK_J):
        _log(f"RegisterHotKey failed error={ctypes.get_last_error()}")
        return 1

    _write_pid({"hotkey": HOTKEY_LABEL, "running": True})
    _log(f"started {HOTKEY_LABEL}")

    try:
        backend.bot()
    except Exception as exc:
        _log(f"backend preload failed: {exc}")

    msg = wintypes.MSG()
    try:
        while True:
            result = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if result == 0:
                break
            if result == -1:
                _log(f"GetMessage failed error={ctypes.get_last_error()}")
                break
            if msg.message == WM_HOTKEY and int(msg.wParam) == HOTKEY_ID:
                previous = int(user32.GetForegroundWindow() or 0)
                try:
                    data = backend.toggle_window(previous_foreground=previous)
                    _log(
                        json.dumps(
                            {
                                "action": data.get("action"),
                                "foreground_before": data.get("foreground_before"),
                                "foreground_restore_target": data.get(
                                    "foreground_restore_target"
                                ),
                                "foreground_restored": data.get(
                                    "foreground_restored"
                                ),
                                "activated": data.get("activated"),
                            },
                            ensure_ascii=False,
                        )
                    )
                except Exception as exc:
                    _log(f"toggle failed: {exc}")
    finally:
        user32.UnregisterHotKey(None, HOTKEY_ID)
        _write_pid({"running": False, "stopped_at": time.time()})
        _log("stopped")
        if mutex:
            kernel32.CloseHandle(mutex)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
