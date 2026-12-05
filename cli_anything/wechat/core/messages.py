"""Message history and pending-message commands."""

from __future__ import annotations

from typing import Any

from cli_anything.wechat.utils import wechat_backend as backend


def list_messages(limit: int = 20) -> dict[str, Any]:
    """Return the last ``limit`` bubbles ordered by vertical position."""
    data = backend.snapshot()
    bubbles = sorted(
        data.get("bubbles") or [],
        key=lambda item: float(item.get("first_y", 0) or 0),
    )
    count = max(0, int(limit))
    selected = bubbles[-count:] if count else []
    messages = [
        {
            "role": item.get("role", ""),
            "text": item.get("text", ""),
            "y": item.get("first_y", 0),
        }
        for item in selected
    ]
    return {"count": len(messages), "messages": messages}


def pending_messages() -> dict[str, Any]:
    """Return unanswered incoming messages for the active chat."""
    data = backend.snapshot()
    result = dict(data.get("pending") or {})
    result["active_title"] = data.get("active_title", "")
    result["no_active_chat"] = bool(data.get("no_active_chat"))
    result["ocr_warning"] = data.get("ocr_warning")
    return result
