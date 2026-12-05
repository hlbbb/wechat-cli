"""Unit tests for the local WeChat database adapter."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from cli_anything.wechat.core import db


def _make_data_dir(root: Path) -> Path:
    (root / "databases" / "wxid_test").mkdir(parents=True)
    (root / "account_keys.json").write_text("{}", encoding="utf-8")
    return root


def test_resolve_data_dir_explicit(tmp_path):
    root = _make_data_dir(tmp_path / "output")
    assert db.resolve_data_dir(str(root)) == root.resolve()


def test_resolve_data_dir_missing(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "_config_data_dir", lambda: None)
    monkeypatch.delenv("WCHAT_DATA_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        db.Path, "home", classmethod(lambda cls: tmp_path / "empty-home")
    )
    with pytest.raises(db.DatabaseUnavailable):
        db.resolve_data_dir(str(tmp_path / "nope"))


def test_parse_output_compact_and_log_prefix():
    assert db._parse_output('log line\n{"total": 2}\n') == {"total": 2}
    assert db._parse_output('{"total": 3}') == {"total": 3}
    with pytest.raises(db.DatabaseError):
        db._parse_output("not json")


def test_run_wchat_builds_command(monkeypatch, tmp_path):
    root = _make_data_dir(tmp_path / "output")
    seen = {}

    class Result:
        returncode = 0
        stdout = '{"ok": true}'
        stderr = ""

    def fake_run(command, **kwargs):
        seen["command"] = command
        return Result()

    monkeypatch.setattr(db.subprocess, "run", fake_run)
    payload = db._run_wchat(["sessions"], data_dir=str(root), refresh=True)
    assert payload == {"ok": True}
    command = seen["command"]
    assert command[:3] == [db.sys.executable, "-m", "wchat_core"]
    assert "--data-dir" in command
    assert "--compact" in command
    assert "--refresh" in command


def test_run_wchat_raises_on_error(monkeypatch, tmp_path):
    root = _make_data_dir(tmp_path / "output")

    class Result:
        returncode = 4
        stdout = ""
        stderr = "database key missing"

    monkeypatch.setattr(db.subprocess, "run", lambda *a, **k: Result())
    with pytest.raises(db.DatabaseError, match="key missing"):
        db._run_wchat(["accounts"], data_dir=str(root), refresh=False)


def test_messages_builds_args(monkeypatch):
    seen = {}

    def fake_run(args, *, data_dir, refresh, timeout=180.0):
        seen.update(args=args, data_dir=data_dir, refresh=refresh)
        return {"messages": []}

    monkeypatch.setattr(db, "_run_wchat", fake_run)
    db.messages(
        "好友",
        date="all",
        days=7,
        start="2026-01-01",
        end="2026-01-31",
        limit=10,
        offset=5,
        include_raw=True,
        data_dir="D:/data",
        refresh=True,
    )
    args = seen["args"]
    assert args[:3] == ["messages", "--chat", "好友"]
    assert args[args.index("--date") + 1] == "all"
    assert args[args.index("--days") + 1] == "7"
    assert args[args.index("--limit") + 1] == "10"
    assert args[args.index("--offset") + 1] == "5"
    assert "--include-raw" in args
    assert seen["refresh"] is True


def test_media_builds_args(monkeypatch):
    seen = {}

    def fake_run(args, *, data_dir, refresh, timeout=180.0):
        seen.update(args=args, data_dir=data_dir, refresh=refresh)
        return {"exported": 0}

    monkeypatch.setattr(db, "_run_wchat", fake_run)
    db.media("好友", "D:/exports", kind="file", date="today", overwrite=True)
    args = seen["args"]
    assert args[:2] == ["media", "--chat"]
    assert args[args.index("--kind") + 1] == "file"
    assert args[args.index("--output-dir") + 1] == "D:/exports"
    assert "--overwrite" in args


def test_accounts_includes_resolved_data_dir(monkeypatch, tmp_path):
    root = _make_data_dir(tmp_path / "output")
    monkeypatch.setattr(db, "_run_wchat", lambda *a, **k: {"accounts": []})
    payload = db.accounts(data_dir=str(root))
    assert payload["data_dir"] == str(root.resolve())
    assert payload["accounts"] == []


def test_doctor_reports_missing_data_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "_config_data_dir", lambda: None)
    monkeypatch.delenv("WCHAT_DATA_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        db.Path, "home", classmethod(lambda cls: tmp_path / "empty-home")
    )
    payload = db.doctor(data_dir=str(tmp_path / "nope"))
    assert payload["ok"] is False
    assert payload["checks"][0]["check"] == "data_dir"
