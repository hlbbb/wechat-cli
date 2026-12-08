"""Read-only local WeChat 4.x database queries via wchat-core-min.

Screen OCR is for the currently visible chat window. This module is for
history, exact timestamps, and original attachments, all read from the local
SQLCipher databases. It never sends anything and never writes to WeChat.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from cli_anything.wechat.utils import wechat_backend as backend


class DatabaseError(backend.BackendError):
    code = "db_error"
    exit_code = 1


class DatabaseUnavailable(backend.BackendError):
    code = "db_unavailable"
    exit_code = 4


def _config_data_dir() -> str | None:
    try:
        cfg = backend.load_config()
    except backend.BackendError:
        return None
    value = cfg.get("wchat_data_dir")
    return str(value).strip() if isinstance(value, str) and value.strip() else None


def resolve_data_dir(explicit: str | None = None) -> Path:
    """Resolve the wchat-core data directory.

    Order: explicit flag, WCHAT_DATA_DIR, `wchat_data_dir` in the bot config,
    then common local locations.
    """
    candidates: list[str] = []
    if explicit:
        candidates.append(explicit)
    env = os.environ.get("WCHAT_DATA_DIR")
    if env:
        candidates.append(env)
    configured = _config_data_dir()
    if configured:
        candidates.append(configured)
    candidates.extend(
        [
            str(Path.home() / "Documents" / "projects" / "WeChatDataAnalysis" / "output"),
            str(Path.cwd() / "output"),
            str(Path.cwd() / "data"),
        ]
    )
    for candidate in candidates:
        path = Path(candidate).expanduser().resolve()
        if (path / "account_keys.json").is_file() and (path / "databases").is_dir():
            return path
    raise DatabaseUnavailable(
        "WeChat database data directory not found. Pass --data-dir to a folder "
        "containing account_keys.json and databases/ (or set WCHAT_DATA_DIR)."
    )


def _parse_output(stdout: str) -> Any:
    text = (stdout or "").strip()
    if not text:
        raise DatabaseError("wchat-core returned no output")
    try:
        return json.loads(text)
    except ValueError:
        for line in reversed(text.splitlines()):
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                return json.loads(line)
            except ValueError:
                continue
    raise DatabaseError(f"wchat-core returned non-JSON output: {text[:300]}")


def _run_wchat(args: list[str], *, data_dir: str | None, refresh: bool, timeout: float = 180.0) -> Any:
    resolved = resolve_data_dir(data_dir)
    command = [
        sys.executable,
        "-m",
        "wchat_core",
        *args,
        "--data-dir",
        str(resolved),
        "--compact",
    ]
    if refresh:
        command.append("--refresh")
    try:
        proc = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise DatabaseUnavailable(
            "wchat-core-min is not installed. Install it into the same Python "
            "environment, for example: pip install wchat-core-min"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise DatabaseError(f"wchat-core timed out after {timeout:.0f}s") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise DatabaseError(f"wchat-core failed (exit {proc.returncode}): {detail[:500]}")
    payload = _parse_output(proc.stdout)
    if isinstance(payload, dict) and payload.get("error"):
        raise DatabaseError(str(payload["error"]))
    return payload


def accounts(data_dir: str | None = None, refresh: bool = False) -> dict[str, Any]:
    payload = _run_wchat(["accounts"], data_dir=data_dir, refresh=refresh, timeout=60)
    return {"data_dir": str(resolve_data_dir(data_dir)), **payload}


def sessions(
    query: str | None = None,
    limit: int = 20,
    data_dir: str | None = None,
    refresh: bool = False,
) -> dict[str, Any]:
    args = ["sessions", "--limit", str(max(1, int(limit)))]
    if query:
        args.extend(["--query", query])
    return _run_wchat(args, data_dir=data_dir, refresh=refresh)


def messages(
    chat: str,
    date: str = "today",
    days: int | None = None,
    start: str | None = None,
    end: str | None = None,
    limit: int = 50,
    offset: int = 0,
    include_raw: bool = False,
    data_dir: str | None = None,
    refresh: bool = False,
) -> dict[str, Any]:
    args = [
        "messages",
        "--chat",
        chat,
        "--date",
        date,
        "--limit",
        str(max(1, int(limit))),
        "--offset",
        str(max(0, int(offset))),
    ]
    if days is not None:
        args.extend(["--days", str(max(1, int(days)))])
    if start:
        args.extend(["--start", start])
    if end:
        args.extend(["--end", end])
    if include_raw:
        args.append("--include-raw")
    return _run_wchat(args, data_dir=data_dir, refresh=refresh)


def media(
    chat: str,
    output_dir: str,
    kind: str = "all",
    date: str = "today",
    days: int | None = None,
    start: str | None = None,
    end: str | None = None,
    overwrite: bool = False,
    data_dir: str | None = None,
    refresh: bool = False,
) -> dict[str, Any]:
    args = [
        "media",
        "--chat",
        chat,
        "--kind",
        kind,
        "--date",
        date,
        "--output-dir",
        output_dir,
    ]
    if days is not None:
        args.extend(["--days", str(max(1, int(days)))])
    if start:
        args.extend(["--start", start])
    if end:
        args.extend(["--end", end])
    if overwrite:
        args.append("--overwrite")
    return _run_wchat(args, data_dir=data_dir, refresh=refresh, timeout=600)


def contacts(query: str, data_dir: str | None = None) -> dict[str, Any]:
    return _run_wchat(
        ["contacts", "--query", query], data_dir=data_dir, refresh=False, timeout=60
    )


def group_members(chat: str, data_dir: str | None = None) -> dict[str, Any]:
    return _run_wchat(
        ["group-members", "--chat", chat], data_dir=data_dir, refresh=False, timeout=60
    )


def doctor(data_dir: str | None = None) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []

    def record(name: str, ok: bool, detail: Any = None, fatal: bool = False) -> None:
        checks.append({"check": name, "ok": bool(ok), "detail": detail, "fatal": fatal})

    try:
        resolved = resolve_data_dir(data_dir)
        record("data_dir", True, str(resolved), fatal=True)
        record("account_keys", (resolved / "account_keys.json").is_file(), fatal=True)
        record("databases", (resolved / "databases").is_dir(), fatal=True)
    except backend.BackendError as exc:
        record("data_dir", False, str(exc), fatal=True)
        return {"ok": False, "checks": checks}

    try:
        import wchat_core  # noqa: F401

        record("wchat_core", True, "importable")
    except Exception as exc:
        record("wchat_core", False, str(exc), fatal=True)

    try:
        payload = accounts(data_dir=data_dir)
        record("accounts", bool(payload.get("accounts")), f"{len(payload.get('accounts') or [])} account(s)")
    except backend.BackendError as exc:
        record("accounts", False, str(exc))

    return {"ok": all(c["ok"] for c in checks if c["fatal"]), "checks": checks}
