"""Text, file, and image sending with database-backed verification."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from ..utils import wechat_backend as backend


def send_text(
    target: str,
    text: str,
    dry_run: bool = False,
    allow_non_whitelist: bool = False,
    foreground: bool = False,
) -> dict[str, Any]:
    """Send text to an exact contact, or preview the send when dry-run."""
    if dry_run:
        result = backend.send_text(
            target,
            text,
            dry_run=True,
            allow_non_whitelist=allow_non_whitelist,
        )
    else:
        with backend.temporary_offscreen() as window_info:
            result = backend.send_text(
                target,
                text,
                dry_run=False,
                allow_non_whitelist=allow_non_whitelist,
                foreground=foreground,
            )
        result = {**result, "window": window_info}
    if dry_run or result.get("dry_run"):
        return result
    if result.get("background"):
        result = {
            **result,
            **_db_verify(
                target,
                kind="text",
                filename=str(text).strip(),
                started_at=result.get("started_at"),
                wait_seconds=15.0,
            ),
        }
    return {**result, "target_matched": True}


def preview_text(target: str, text: str) -> dict[str, Any]:
    """Validate a send without touching the WeChat input box."""
    return send_text(target, text, dry_run=True)


def _db_verify(
    target: str,
    *,
    kind: str,
    filename: str | None = None,
    expected_count: int = 1,
    started_at: int | None = None,
    wait_seconds: float = 45.0,
) -> dict[str, Any]:
    """Poll the local database until the sent attachment appears."""
    from . import db

    threshold = int(started_at or time.time()) - 5
    deadline = time.time() + max(1.0, wait_seconds)
    last_error = None
    while time.time() < deadline:
        try:
            head = db.messages(target, date="today", limit=1, offset=0, refresh=True)
            total = int(head.get("total") or 0)
            offset = max(0, total - 20)
            payload = db.messages(
                target,
                date="today",
                limit=20,
                offset=offset,
                refresh=False,
            )
        except backend.BackendError as exc:
            last_error = str(exc)
            time.sleep(2.0)
            continue
        matches = []
        for message in payload.get("messages") or []:
            if int(message.get("timestamp") or 0) < threshold:
                continue
            if message.get("kind") != kind:
                continue
            if kind in {"file", "text"} and filename and message.get("text") != filename:
                continue
            matches.append(
                {
                    "local_id": message.get("local_id"),
                    "time": message.get("time"),
                    "text": message.get("text"),
                    "sender": message.get("sender"),
                }
            )
        if len(matches) >= expected_count:
            return {
                "verified": True,
                "verification": "db_message",
                "matched_messages": matches[:expected_count],
            }
        time.sleep(2.0)
    return {
        "verified": False,
        "verification": "not_found",
        "retryable": False,
        "warning": last_error
        or "The attachment was pasted and Enter was pressed, but it did not appear in the local database "
        "before the timeout. Check the chat manually before retrying.",
    }


def send_file(
    target: str,
    path: str | Path,
    dry_run: bool = False,
    allow_non_whitelist: bool = False,
    wait_seconds: float = 45.0,
) -> dict[str, Any]:
    """Send one file and verify it in the local database."""
    source = Path(path).expanduser().resolve()
    if dry_run:
        result = backend.send_file(
            target,
            source,
            dry_run=True,
            allow_non_whitelist=allow_non_whitelist,
        )
    else:
        with backend.temporary_offscreen() as window_info:
            result = backend.send_file(
                target,
                source,
                dry_run=False,
                allow_non_whitelist=allow_non_whitelist,
            )
        result = {**result, "window": window_info}
    if dry_run or result.get("dry_run"):
        return result
    return {
        **result,
        **_db_verify(
            target,
            kind="file",
            filename=source.name,
            started_at=result.get("started_at"),
            wait_seconds=wait_seconds,
        ),
    }


def send_image(
    target: str,
    paths: list[str | Path],
    dry_run: bool = False,
    allow_non_whitelist: bool = False,
    wait_seconds: float = 45.0,
) -> dict[str, Any]:
    """Send one or more images and verify them in the local database."""
    resolved = [Path(path).expanduser().resolve() for path in paths]
    if dry_run:
        result = backend.send_image(
            target,
            resolved,
            dry_run=True,
            allow_non_whitelist=allow_non_whitelist,
        )
    else:
        with backend.temporary_offscreen() as window_info:
            result = backend.send_image(
                target,
                resolved,
                dry_run=False,
                allow_non_whitelist=allow_non_whitelist,
            )
        result = {**result, "window": window_info}
    if dry_run or result.get("dry_run"):
        return result
    return {
        **result,
        **_db_verify(
            target,
            kind="image",
            expected_count=len(resolved),
            started_at=result.get("started_at"),
            wait_seconds=wait_seconds,
        ),
    }


def preview_file(target: str, path: str | Path) -> dict[str, Any]:
    return send_file(target, path, dry_run=True)


def preview_image(target: str, paths: list[str | Path]) -> dict[str, Any]:
    return send_image(target, paths, dry_run=True)
