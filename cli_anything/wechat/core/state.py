"""Read-only state inspection commands."""

from __future__ import annotations

from typing import Any

from cli_anything.wechat.utils import wechat_backend as backend


def _is_whitelisted(title: str) -> bool:
    try:
        return backend.is_whitelisted(title, backend.load_config())
    except backend.BackendError:
        return False


def snapshot() -> dict[str, Any]:
    """Return the backend snapshot with the active chat's whitelist status."""
    data = backend.snapshot()
    result = dict(data)
    result["whitelisted"] = _is_whitelisted(str(data.get("active_title") or ""))
    return result


def layout() -> dict[str, Any]:
    """Return calibrated layout values plus a width recommendation."""
    img, info = backend.capture()
    values = dict(backend.layout_of(img))
    values["recommended_width"] = 1000
    values["too_narrow"] = info.width < 1000
    return values


def active() -> dict[str, Any]:
    """Return the active chat title, whitelist status and group heuristic."""
    img, _info = backend.capture()
    values = backend.layout_of(img)
    title = backend.active_title(img, values)
    return {
        "active_title": title,
        "whitelisted": _is_whitelisted(title),
        "is_group": backend.is_group(title),
    }
