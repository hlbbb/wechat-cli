"""Contact list and contact switching commands."""

from __future__ import annotations

from typing import Any

from cli_anything.wechat.utils import wechat_backend as backend


def _whitelist() -> list[str]:
    try:
        return backend.whitelist_targets(backend.load_config())
    except backend.BackendError:
        return []


def list_contacts() -> dict[str, Any]:
    """Return sidebar conversations annotated with whitelist membership."""
    img, _info = backend.capture()
    values = backend.layout_of(img)
    entries = backend.sidebar_entries(img, values)
    whitelist = _whitelist()
    contacts = [
        {
            "name": entry.get("name", ""),
            "preview": entry.get("preview", ""),
            "unread": bool(entry.get("unread")),
            "is_group": bool(entry.get("is_group")),
            "y": entry.get("y", 0),
            "in_whitelist": any(
                backend.names_equal(entry.get("name"), name) for name in whitelist
            ),
        }
        for entry in entries
    ]
    return {"count": len(contacts), "contacts": contacts}


def open_contact(name: str) -> dict[str, Any]:
    """Switch to ``name`` and verify the active chat title."""
    return backend.open_contact(name)
