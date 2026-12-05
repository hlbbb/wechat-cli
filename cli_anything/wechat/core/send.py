"""Text, file, and image sending with database-backed verification."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from ..utils import wechat_backend as backend


_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}


def send_text(
    target: str,
    text: str,
    dry_run: bool = False,
    allow_non_whitelist: bool = False,
    foreground: bool = False,
) -> dict[str, Any]:
    """Send text to an exact contact, or preview the send when dry-run."""
    result = backend.send_text(
        target,
        text,
        dry_run=dry_run,
        allow_non_whitelist=allow_non_whitelist,
        foreground=foreground,
    )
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
        wechat_hwnd = result.get("hwnd")
        foreground_before = result.get("foreground_before")
        if wechat_hwnd and foreground_before:
            after_verify = backend.restore_foreground_if_wechat(
                foreground_before, wechat_hwnd
            )
            result = {
                **result,
                "foreground_restored_after_verify": after_verify,
                "foreground_restored": bool(
                    result.get("foreground_restored") and after_verify
                ),
            }
    return {**result, "target_matched": True}


def preview_text(target: str, text: str) -> dict[str, Any]:
    """Validate a send without touching the WeChat input box."""
    return send_text(target, text, dry_run=True)


def _db_verify(
    target: str,
    *,
    kind: str | None = None,
    kinds: set[str] | None = None,
    filename: str | None = None,
    filenames: set[str] | None = None,
    require_image_ext: bool = False,
    expected_count: int = 1,
    started_at: int | None = None,
    wait_seconds: float = 45.0,
) -> dict[str, Any]:
    """Poll the local database until the sent attachment appears."""
    from . import db

    allowed_kinds = set(kinds or ())
    if kind:
        allowed_kinds.add(kind)
    if not allowed_kinds:
        raise ValueError("_db_verify requires kind or kinds")
    expected_names = {str(name) for name in (filenames or ()) if str(name).strip()}
    if filename and str(filename).strip():
        expected_names.add(str(filename))
    folded_names = {name.casefold() for name in expected_names}

    def matches_name(message_text: Any) -> bool:
        value = str(message_text or "")
        if not expected_names:
            return True
        if value in expected_names or value.casefold() in folded_names:
            return True
        try:
            base = Path(value).name
        except (OSError, ValueError):
            base = value
        return base in expected_names or base.casefold() in folded_names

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
        account = str(payload.get("account") or "")
        matches = []
        for message in payload.get("messages") or []:
            if int(message.get("timestamp") or 0) < threshold:
                continue
            sender = str(message.get("sender") or "")
            sender_username = str(message.get("sender_username") or "")
            outgoing = sender == "我" or bool(account and sender_username == account)
            if not outgoing:
                continue
            message_kind = str(message.get("kind") or "")
            if message_kind not in allowed_kinds:
                continue
            if message_kind in {"file", "text"} and not matches_name(message.get("text")):
                continue
            if message_kind == "file" and require_image_ext:
                file_ext = str(message.get("file_ext") or "").strip().lower().lstrip(".")
                if f".{file_ext}" not in _IMAGE_EXTENSIONS:
                    continue
            matches.append(
                {
                    "local_id": message.get("local_id"),
                    "time": message.get("time"),
                    "text": message.get("text"),
                    "sender": message.get("sender"),
                    "sender_username": message.get("sender_username"),
                    "file_ext": message.get("file_ext"),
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
    foreground: bool = False,
) -> dict[str, Any]:
    """Send one file and verify it in the local database."""
    source = Path(path).expanduser().resolve()
    result = backend.send_file(
        target,
        source,
        dry_run=dry_run,
        allow_non_whitelist=allow_non_whitelist,
        foreground=foreground,
    )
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
    foreground: bool = False,
) -> dict[str, Any]:
    """Send one or more images and verify them in the local database."""
    resolved = [Path(path).expanduser().resolve() for path in paths]
    result = backend.send_image(
        target,
        resolved,
        dry_run=dry_run,
        allow_non_whitelist=allow_non_whitelist,
        foreground=foreground,
    )
    if dry_run or result.get("dry_run"):
        return result
    return {
        **result,
        **_db_verify(
            target,
            kinds={"image", "file"},
            filenames={path.name for path in resolved},
            require_image_ext=True,
            expected_count=len(resolved),
            started_at=result.get("started_at"),
            wait_seconds=wait_seconds,
        ),
    }


def preview_file(target: str, path: str | Path) -> dict[str, Any]:
    return send_file(target, path, dry_run=True)


def preview_image(target: str, paths: list[str | Path]) -> dict[str, Any]:
    return send_image(target, paths, dry_run=True)
