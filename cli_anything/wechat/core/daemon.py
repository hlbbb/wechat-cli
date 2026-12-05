"""Background daemon lifecycle."""

from __future__ import annotations

from typing import Any

from ..utils import wechat_backend as backend


def start() -> dict[str, Any]:
    """Start the upstream auto-reply daemon."""
    return backend.daemon_start()


def stop() -> dict[str, Any]:
    """Stop the upstream auto-reply daemon."""
    return backend.daemon_stop()


def status() -> dict[str, Any]:
    """Report whether the daemon is running."""
    return backend.daemon_status()


def logs(limit: int = 80) -> dict[str, Any]:
    """Return the most recent daemon log lines."""
    return backend.daemon_logs(limit)
