"""E2E and installed-subprocess tests for the WeChat harness.

No test sends a real message or deletes a document. Real window tests skip
when WeChat or the configuration is unavailable.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from cli_anything.wechat.utils import wechat_backend as backend


PROJECT_HOME = Path(__file__).resolve().parents[4]


def _resolve_cli(name: str) -> list[str]:
    """Resolve the installed CLI, or fall back to module execution."""
    force = os.environ.get("CLI_ANYTHING_FORCE_INSTALLED", "").strip() == "1"
    path = shutil.which(name)
    if path:
        print(f"[_resolve_cli] Using installed command: {path}")
        return [path]
    if force:
        raise RuntimeError(f"{name} not found in PATH. Install with: pip install -e .")
    module = "cli_anything.wechat.wechat_cli"
    print(f"[_resolve_cli] Falling back to: {sys.executable} -m {module}")
    return [sys.executable, "-m", module]


def _live_ready() -> bool:
    try:
        backend.set_home(PROJECT_HOME)
        hwnd = backend.require_window()
        if not backend.window_state(hwnd)["readable"]:
            return False
        backend.load_config()
        return True
    except Exception:
        return False


def _dry_run_target() -> str | None:
    """Pick a current conversation that is also whitelisted, if available."""
    try:
        backend.set_home(PROJECT_HOME)
        cfg = backend.load_config()
        allowed = {
            name
            for name in cfg.get("whitelist") or []
            if isinstance(name, str) and name.strip()
        }
        if not allowed:
            return None
        hwnd = backend.require_window()
        if not backend.window_state(hwnd)["readable"]:
            return None
        image, _info = backend.capture(hwnd)
        layout = backend.layout_of(image)
        entries = backend.sidebar_entries(image, layout, backend.rois_of(layout))
        for entry in entries:
            name = str(entry.get("name") or entry.get("raw") or "").strip()
            if backend.is_whitelisted(name, cfg) and name in allowed:
                return name
    except Exception:
        return None
    return None


live = pytest.mark.skipif(not _live_ready(), reason="WeChat window or config unavailable")
dry_run_live = pytest.mark.skipif(
    not _live_ready() or not _dry_run_target(),
    reason="No whitelisted contact visible in the current conversation list",
)


class TestCLISubprocess:
    CLI_BASE = _resolve_cli("cli-anything-wechat")

    def _run(
        self,
        args: list[str],
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            self.CLI_BASE + args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=check,
        )

    def test_help(self):
        result = self._run(["--help"])
        assert "Agent-native CLI" in result.stdout
        for group in (
            "app",
            "state",
            "contacts",
            "messages",
            "send",
            "reply",
            "kb",
            "daemon",
            "config",
            "db",
        ):
            assert group in result.stdout

    def test_version(self):
        result = self._run(["--version"])
        assert "1.0.0" in result.stdout

    def test_json_config_path(self):
        result = self._run(["--home", str(PROJECT_HOME), "--json", "config", "path"])
        payload = json.loads(result.stdout)
        assert payload["ok"] is True
        assert payload["command"] == "config.path"
        assert "elapsed_ms" in payload["meta"]

    def test_json_unknown_command_error(self):
        result = self._run(["--json", "does-not-exist"], check=False)
        assert result.returncode != 0
        payload = json.loads(result.stdout)
        assert payload["ok"] is False
        assert payload["error"] == "usage_error"

    def test_json_missing_option_error(self):
        result = self._run(["--json", "send", "text", "-t", "someone"], check=False)
        assert result.returncode != 0
        payload = json.loads(result.stdout)
        assert payload["ok"] is False
        assert payload["error"] == "usage_error"

    def test_json_config_get_redacts_api_key(self):
        result = self._run(
            ["--home", str(PROJECT_HOME), "--json", "config", "get", "openai_api.api_key"],
            check=False,
        )
        payload = json.loads(result.stdout)
        if result.returncode == 0 and payload.get("ok") is True:
            assert payload["data"]["value"] in {"", "[REDACTED]"}
        else:
            assert result.returncode == 4
            assert payload["ok"] is False
            assert payload["error"] in {"config_missing", "config_invalid"}
            assert payload["exit_code"] == 4
            assert "sk-" not in payload.get("message", "")

    def test_json_db_accounts_when_available(self):
        result = self._run(
            ["--home", str(PROJECT_HOME), "--json", "db", "accounts"], check=False
        )
        payload = json.loads(result.stdout)
        if not payload.get("ok") and payload.get("error") == "db_unavailable":
            pytest.skip("Local WeChat database data dir not configured")
        assert payload["ok"] is True
        assert "accounts" in payload["data"]

    def test_json_target_mismatch(self):
        result = self._run(
            [
                "--home",
                str(PROJECT_HOME),
                "--json",
                "send",
                "text",
                "-t",
                "绝不存在的好友_9f2c",
                "--text",
                "test",
                "--dry-run",
            ],
            check=False,
        )
        if result.returncode == 0:
            pytest.skip("A contact with this sentinel name unexpectedly exists")
        payload = json.loads(result.stdout)
        assert payload["ok"] is False
        assert payload["error"] == "target_mismatch"
        assert payload["exit_code"] == result.returncode


@live
class TestLiveWindow:
    CLI_BASE = _resolve_cli("cli-anything-wechat")

    def _run(self, args: list[str]) -> dict:
        result = subprocess.run(
            self.CLI_BASE + ["--home", str(PROJECT_HOME), "--json", *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        )
        payload = json.loads(result.stdout)
        assert payload["ok"] is True, payload
        return payload

    def test_app_status(self):
        payload = self._run(["app", "status"])
        assert payload["data"]["hwnd"] > 0
        assert payload["data"]["readable"] is True

    def test_app_capture(self, tmp_path):
        output = tmp_path / "wechat-window.png"
        payload = self._run(["app", "capture", "-o", str(output)])
        data = payload["data"]
        assert Path(data["path"]).is_file()
        assert data["width"] > 0 and data["height"] > 0
        assert len(data["sha256"]) == 64

    def test_state_layout(self):
        data = self._run(["state", "layout"])["data"]
        for key in ("sidebar_w", "chat_start_x", "header_h", "input_h"):
            assert isinstance(data[key], (int, float))
            assert data[key] > 0

    def test_state_snapshot(self):
        data = self._run(["state", "snapshot"])["data"]
        assert "active_title" in data
        assert isinstance(data["bubbles"], list)
        assert "pending" in data

    def test_state_active(self):
        data = self._run(["state", "active"])["data"]
        assert "active_title" in data
        assert "whitelisted" in data

    def test_contacts_list(self):
        data = self._run(["contacts", "list"])["data"]
        assert isinstance(data["contacts"], list)
        assert data["count"] > 0
        assert data["count"] == len(data["contacts"])

    def test_messages_pending(self):
        data = self._run(["messages", "pending"])["data"]
        assert isinstance(data["items"], list)
        assert isinstance(data["count"], int)

    @dry_run_live
    def test_send_dry_run_never_sends(self):
        target = _dry_run_target()
        assert target is not None
        data = self._run(
            ["send", "text", "-t", target, "--text", "CLI dry-run test", "--dry-run"]
        )["data"]
        assert data.get("dry_run") is True
        assert "would_send" in data
