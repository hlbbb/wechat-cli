"""AI reply drafting and sending."""

from __future__ import annotations

from typing import Any

from ..utils import wechat_backend as backend
from . import send as send_mod


def _pending_for(target: str) -> str:
    """Switch to the target first, then read its pending messages.

    Reading the currently active chat and then sending to a different contact
    is a cross-conversation data leak; always open the target first.
    """
    backend.open_contact(target)
    snapshot = backend.snapshot()
    active = snapshot.get("active_title")
    if not backend.verify_target(active, target):
        raise backend.TargetMismatch(
            f"Active chat is '{active or 'unknown'}', not '{target}'; refusing to read pending."
        )
    combined = str((snapshot.get("pending") or {}).get("combined") or "").strip()
    if not combined:
        raise ValueError("No pending incoming messages to reply to")
    return combined


def _generate(target: str, incoming: str) -> dict[str, Any]:
    return backend.generate_reply(target, incoming)


def draft(
    target: str,
    text: str | None = None,
    *,
    allow_non_whitelist: bool = False,
) -> dict[str, Any]:
    """Generate a reply draft without sending it."""
    backend.assert_sendable(
        target,
        backend.load_config(),
        allow_non_whitelist=allow_non_whitelist,
    )
    incoming = str(text or "").strip() or _pending_for(target)
    generated = _generate(target, incoming)
    return {
        "target": target,
        "incoming": incoming,
        "draft": generated["reply"],
        "elapsed_ms": generated.get("elapsed_ms"),
        "sent": False,
    }


def auto(
    target: str,
    dry_run: bool = False,
    *,
    allow_non_whitelist: bool = False,
) -> dict[str, Any]:
    """Read pending messages, generate a reply, and optionally send it."""
    backend.assert_sendable(
        target,
        backend.load_config(),
        allow_non_whitelist=allow_non_whitelist,
    )
    incoming = _pending_for(target)
    generated = _generate(target, incoming)
    reply_text = generated["reply"]

    if dry_run:
        return {"sent": False, "dry_run": True, "draft": reply_text}

    sent = send_mod.send_text(
        target,
        reply_text,
        allow_non_whitelist=allow_non_whitelist,
    )
    return {
        "sent": bool(sent.get("sent")),
        "verified": bool(sent.get("verified")),
        "verification": sent.get("verification"),
        "retryable": bool(sent.get("retryable", False)),
        "draft": reply_text,
        "incoming": incoming,
    }
