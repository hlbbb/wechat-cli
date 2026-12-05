"""Application-level read commands: status, capture and doctor."""

from __future__ import annotations

from typing import Any

from cli_anything.wechat.utils import wechat_backend as backend


def status() -> dict[str, Any]:
    """Report window, daemon and configuration state without capturing.

    A minimized/off-screen window must still produce a useful status response,
    so this never calls ``capture()``.
    """
    hwnd = backend.require_window()
    state = backend.window_state(hwnd)
    try:
        cfg = backend.load_config()
        api_key_configured = backend.config_has_key(cfg)
    except backend.BackendError:
        api_key_configured = False
    return {
        "hwnd": hwnd,
        "window": state,
        "readable": state["readable"],
        "daemon": backend.daemon_status(),
        "config_path": str(backend.config_path()),
        "api_key_configured": api_key_configured,
    }


def capture(output: str) -> dict[str, Any]:
    """Capture the WeChat window to ``output`` and describe the image."""
    img, info = backend.capture()
    path = backend.save_png(img, output)
    return {
        "path": str(path),
        "width": info.width,
        "height": info.height,
        "sha256": backend.image_sha256(img),
    }


def doctor() -> dict[str, Any]:
    """Run the backend's full self-check."""
    return backend.doctor()
