"""Click entry point and REPL for the WeChat CLI-Anything harness."""

from __future__ import annotations

import importlib
import json
import os
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

import click

from cli_anything.wechat import __version__
from cli_anything.wechat.utils import wechat_backend as backend
from cli_anything.wechat.utils.repl_skin import ReplSkin


_REPL_MODE = False


def _force_utf8() -> None:
    """Keep JSON output UTF-8 even when stdout is a Windows pipe."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _core(module_name: str) -> Any:
    """Import a core module lazily so ``--help`` works while modules are built."""
    return importlib.import_module(f"cli_anything.wechat.core.{module_name}")


def _call(module_name: str, names: tuple[str, ...], *args: Any, **kwargs: Any) -> Any:
    """Call the first matching core function, keeping the CLI contract thin."""
    module = _core(module_name)
    for name in names:
        func = getattr(module, name, None)
        if callable(func):
            return func(*args, **kwargs)
    joined = ", ".join(names)
    raise backend.Unsupported(f"core.{module_name} does not expose any of: {joined}")


def _jsonable(value: Any) -> Any:
    """Convert common Python values into JSON-safe structures."""
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(item) for item in value]
    if hasattr(value, "__dataclass_fields__"):
        return _jsonable(
            {field: getattr(value, field) for field in value.__dataclass_fields__}
        )
    if hasattr(value, "as_dict") and callable(value.as_dict):
        return _jsonable(value.as_dict())
    if type(value).__module__.startswith("numpy") and hasattr(value, "item"):
        return value.item()
    return value


def _root(ctx: click.Context) -> dict[str, Any]:
    root = ctx.find_root()
    if not isinstance(root.obj, dict):
        root.obj = {}
    return root.obj


def _use_json(ctx: click.Context) -> bool:
    return bool(_root(ctx).get("use_json"))


def _root_dry_run(ctx: click.Context) -> bool:
    return bool(_root(ctx).get("dry_run"))


_AUTO_OFFSCREEN_COMMANDS = {"state", "messages", "contacts"}


def _auto_offscreen_enabled(
    invoked_subcommand: str | None,
    *,
    restore: bool,
    dry_run: bool,
    default: bool,
) -> bool:
    """Auto-park only read-only window commands, never send/reply or dry-run."""
    return bool(
        invoked_subcommand in _AUTO_OFFSCREEN_COMMANDS
        and not restore
        and not dry_run
        and default
    )


def _emit_error(
    command: str,
    code: str,
    message: str,
    exit_code: int,
    use_json: bool,
) -> None:
    if use_json:
        payload = {
            "ok": False,
            "command": command,
            "error": code,
            "message": message,
            "exit_code": int(exit_code),
        }
        click.echo(json.dumps(payload, ensure_ascii=False))
    else:
        click.echo(f"Error [{code}]: {message}", err=True)
    raise SystemExit(int(exit_code))


def _run(
    ctx: click.Context,
    command: str,
    func: Callable[[], Any],
    human: Callable[[Any], list[str]] | None = None,
) -> None:
    started = time.perf_counter()
    try:
        data = func()
    except SystemExit:
        raise
    except backend.BackendError as exc:
        code = str(getattr(exc, "code", "internal_error") or "internal_error")
        exit_code = int(getattr(exc, "exit_code", 1) or 1)
        message = str(exc)
        hint = getattr(exc, "hint", None)
        if hint:
            message = f"{message} {hint}"
        _emit_error(command, code, message, exit_code, _use_json(ctx))
    except Exception as exc:  # noqa: BLE001 - CLI boundary
        _emit_error(command, "internal_error", str(exc), 1, _use_json(ctx))

    lines: list[str] | None = None
    if human is not None:
        try:
            lines = human(data)
        except Exception:  # pragma: no cover - human output is best effort
            lines = None
    payload = {
        "ok": True,
        "command": command,
        "data": _redact_payload(_jsonable(data)),
        "meta": {"elapsed_ms": round((time.perf_counter() - started) * 1000, 1)},
    }
    if _use_json(ctx):
        click.echo(json.dumps(payload, ensure_ascii=False))
    elif lines:
        for line in lines:
            click.echo(line)
    else:
        click.echo(json.dumps(payload["data"], ensure_ascii=False, indent=2))


def _get(data: Any, key: str, default: Any = None) -> Any:
    if isinstance(data, dict):
        return data.get(key, default)
    return default


def _items(data: Any, *keys: str) -> list[dict[str, Any]]:
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if isinstance(data, dict):
        for key in keys:
            value = data.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
    return []


def _redact_key(key: str, value: Any) -> Any:
    if _is_sensitive_key(key):
        return "[REDACTED]" if value else value
    return backend.redact(value)


_SENSITIVE_PARTS = (
    "api_key",
    "apikey",
    "access_token",
    "token",
    "secret",
    "password",
    "authorization",
)


def _is_sensitive_key(key: Any) -> bool:
    lowered = str(key or "").lower().replace("-", "_")
    return any(part in lowered for part in _SENSITIVE_PARTS)


def _redact_payload(value: Any) -> Any:
    """Recursively mask credentials, including ``{"key": ..., "value": ...}``."""
    if isinstance(value, dict):
        masked: dict[str, Any] = {}
        flag_key = value.get("key")
        for key, item in value.items():
            if key == "value" and isinstance(flag_key, str) and _is_sensitive_key(flag_key):
                masked[key] = "[REDACTED]" if item else item
            elif _is_sensitive_key(key):
                masked[key] = "[REDACTED]" if item else item
            else:
                masked[key] = _redact_payload(item)
        return masked
    if isinstance(value, list):
        return [_redact_payload(item) for item in value]
    return value


def _window_readable(data: Any) -> bool:
    """Treat a minimized/offscreen window as not ready for OCR."""
    window = _get(data, "window", {})
    width = int(_get(window, "width", 0) or 0)
    height = int(_get(window, "height", 0) or 0)
    left = int(_get(window, "left", 0) or 0)
    top = int(_get(window, "top", 0) or 0)
    if _get(window, "minimized") or _get(window, "visible") is False:
        return False
    return width >= 320 and height >= 240 and left > -10000 and top > -10000


def _readable_window() -> Any:
    """Return the first visible WeChat window, skipping hidden shell windows."""
    module = backend.bot()
    candidates: list[dict[str, Any]] = []

    def enum_proc(hwnd: int, _lparam: int) -> bool:
        class_name = module.ctypes.create_unicode_buffer(256)
        module.user32.GetClassNameW(hwnd, class_name, 256)
        if "Qt51514QWindowIcon" not in class_name.value and "WeChatMainWndForPC" not in class_name.value:
            return True
        rect = module.wintypes.RECT()
        module.user32.GetWindowRect(hwnd, module.ctypes.byref(rect))
        width = int(rect.right - rect.left)
        height = int(rect.bottom - rect.top)
        title = module.ctypes.create_unicode_buffer(256)
        module.user32.GetWindowTextW(hwnd, title, 256)
        candidates.append(
            {
                "hwnd": int(hwnd),
                "width": width,
                "height": height,
                "left": int(rect.left),
                "top": int(rect.top),
                "title": title.value,
                "visible": bool(module.user32.IsWindowVisible(hwnd)),
                "minimized": bool(module.user32.IsIconic(hwnd)),
            }
        )
        return True

    try:
        callback = module.WNDENUMPROC(enum_proc)
        module.user32.EnumWindows(callback, 0)
    except Exception:
        return None
    readable = [item for item in candidates if _window_readable({"window": item})]
    if not readable:
        return None
    return max(readable, key=lambda item: item["width"] * item["height"])


def _wechat_windows() -> list[dict[str, Any]]:
    """Enumerate WeChat top-level windows for diagnostics."""
    module = backend.bot()
    rows: list[dict[str, Any]] = []

    def enum_proc(hwnd: int, _lparam: int) -> bool:
        class_name = module.ctypes.create_unicode_buffer(256)
        module.user32.GetClassNameW(hwnd, class_name, 256)
        if "Qt51514QWindowIcon" not in class_name.value and "WeChatMainWndForPC" not in class_name.value:
            return True
        rect = module.wintypes.RECT()
        module.user32.GetWindowRect(hwnd, module.ctypes.byref(rect))
        title = module.ctypes.create_unicode_buffer(256)
        module.user32.GetWindowTextW(hwnd, title, 256)
        rows.append(
            {
                "hwnd": int(hwnd),
                "title": title.value,
                "visible": bool(module.user32.IsWindowVisible(hwnd)),
                "minimized": bool(module.user32.IsIconic(hwnd)),
                "width": int(rect.right - rect.left),
                "height": int(rect.bottom - rect.top),
                "left": int(rect.left),
                "top": int(rect.top),
            }
        )
        return True

    try:
        callback = module.WNDENUMPROC(enum_proc)
        module.user32.EnumWindows(callback, 0)
    except Exception:
        return []
    return rows


def _capture_readable() -> tuple[Any, Any]:
    """Capture the visible WeChat window instead of a hidden shell window."""
    window = _readable_window()
    if window is None:
        return backend.capture()
    return backend.capture(window["hwnd"])


@click.group(
    invoke_without_command=True,
    context_settings={"help_option_names": ["-h", "--help"]},
)
@click.option("--json", "use_json", is_flag=True, help="Emit one-line JSON output.")
@click.option(
    "--home",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="WeChat-AI-AutoReply project folder.",
)
@click.option("--dry-run", "dry_run", is_flag=True, help="Validate without writing or sending.")
@click.option(
    "--restore",
    "restore_window",
    is_flag=True,
    help="Restore WeChat to a readable position before running the command.",
)
@click.option(
    "--offscreen",
    "offscreen",
    is_flag=True,
    help="Park WeChat off-screen before running the command (no desktop footprint).",
)
@click.version_option(__version__, prog_name="cli-anything-wechat")
@click.pass_context
def cli(
    ctx: click.Context,
    use_json: bool,
    home: Path | None,
    dry_run: bool,
    restore_window: bool,
    offscreen: bool,
) -> None:
    """Agent-native CLI for Windows WeChat desktop automation."""
    ctx.ensure_object(dict)
    ctx.obj.update(
        {
            "use_json": use_json,
            "home": home,
            "dry_run": dry_run,
            "restore": restore_window,
            "offscreen": offscreen,
        }
    )
    if home is not None:
        try:
            backend.set_home(home)
        except backend.BackendError as exc:
            code = str(getattr(exc, "code", "internal_error") or "internal_error")
            exit_code = int(getattr(exc, "exit_code", 1) or 1)
            _emit_error("root", code, str(exc), exit_code, use_json)
    if restore_window and ctx.invoked_subcommand not in {None, "app"}:
        try:
            backend.restore_window()
        except backend.BackendError as exc:
            code = str(getattr(exc, "code", "internal_error") or "internal_error")
            exit_code = int(getattr(exc, "exit_code", 1) or 1)
            _emit_error("root", code, str(exc), exit_code, use_json)
    auto_offscreen = _auto_offscreen_enabled(
        ctx.invoked_subcommand,
        restore=restore_window,
        dry_run=dry_run,
        default=backend.default_offscreen(),
    )
    if (offscreen or auto_offscreen) and ctx.invoked_subcommand not in {None, "app"}:
        try:
            backend.park_offscreen()
        except backend.BackendError as exc:
            code = str(getattr(exc, "code", "internal_error") or "internal_error")
            exit_code = int(getattr(exc, "exit_code", 1) or 1)
            _emit_error("root", code, str(exc), exit_code, use_json)
    if ctx.invoked_subcommand is None:
        ctx.invoke(repl)


@cli.group("app")
def app_group() -> None:
    """Inspect WeChat, capture the window, and run diagnostics."""


@app_group.command("status")
@click.pass_context
def app_status(ctx: click.Context) -> None:
    """Check whether WeChat is running and report its window."""
    _run(
        ctx,
        "app.status",
        _app_status_data,
        lambda data: [
            f"readable: {_get(data, 'readable')}",
            f"hwnd: {_get(data, 'hwnd')}",
            f"version: {_get(_get(data, 'window', {}), 'version')}",
            f"window: {_get(_get(data, 'window', {}), 'width')}x{_get(_get(data, 'window', {}), 'height')}",
            f"daemon: {_get(_get(data, 'daemon', {}), 'running')}",
        ],
    )


def _app_status_data() -> dict[str, Any]:
    """Report window state without capturing; works while minimized."""
    data = dict(_call("app", ("status",)))
    data["readable"] = bool(data.get("readable"))
    data["windows"] = _wechat_windows()
    return data


@app_group.command("restore")
@click.pass_context
def app_restore(ctx: click.Context) -> None:
    """Restore a minimized/off-screen window and return focus to the previous window."""
    if _root_dry_run(ctx):
        _run(
            ctx,
            "app.restore",
            lambda: {"dry_run": True, "would_restore": True},
            lambda data: ["dry-run: window not moved"],
        )
        return
    _run(
        ctx,
        "app.restore",
        lambda: backend.restore_window(),
        lambda data: [
            f"restored: {_get(data, 'restored')}",
            f"window: {_get(_get(data, 'after', {}), 'width')}x{_get(_get(data, 'after', {}), 'height')}",
            f"readable: {_get(_get(data, 'after', {}), 'readable')}",
            f"foreground_restored: {_get(data, 'foreground_restored')}",
        ],
    )


@app_group.command("offscreen")
@click.pass_context
def app_offscreen(ctx: click.Context) -> None:
    """Park WeChat off-screen so it does not occupy the desktop."""
    if _root_dry_run(ctx):
        _run(
            ctx,
            "app.offscreen",
            lambda: {"dry_run": True, "would_park": True},
            lambda data: ["dry-run: window not moved"],
        )
        return
    _run(
        ctx,
        "app.offscreen",
        lambda: backend.park_offscreen(),
        lambda data: [
            f"parked: {_get(data, 'parked')}",
            f"position: {_get(_get(data, 'after', {}), 'left')},{_get(_get(data, 'after', {}), 'top')}",
            f"size: {_get(_get(data, 'after', {}), 'width')}x{_get(_get(data, 'after', {}), 'height')}",
            f"foreground_restored: {_get(data, 'foreground_restored')}",
        ],
    )


@app_group.command("onscreen")
@click.pass_context
def app_onscreen(ctx: click.Context) -> None:
    """Bring an off-screen WeChat back to its saved desktop position."""
    if _root_dry_run(ctx):
        _run(
            ctx,
            "app.onscreen",
            lambda: {"dry_run": True, "would_restore": True},
            lambda data: ["dry-run: window not moved"],
        )
        return
    _run(
        ctx,
        "app.onscreen",
        lambda: backend.bring_onscreen(),
        lambda data: [
            f"onscreen: {_get(data, 'onscreen')}",
            f"position: {_get(_get(data, 'after', {}), 'left')},{_get(_get(data, 'after', {}), 'top')}",
            f"size: {_get(_get(data, 'after', {}), 'width')}x{_get(_get(data, 'after', {}), 'height')}",
        ],
    )


@app_group.command("toggle")
@click.pass_context
def app_toggle(ctx: click.Context) -> None:
    """Toggle WeChat between off-screen residency and a usable window."""
    if _root_dry_run(ctx):
        _run(
            ctx,
            "app.toggle",
            lambda: {"dry_run": True, "would_toggle": True},
            lambda data: ["dry-run: window not moved"],
        )
        return
    _run(
        ctx,
        "app.toggle",
        lambda: backend.toggle_window(),
        lambda data: [
            f"action: {data.get('action')}",
            f"position: {_get(_get(data, 'after', {}), 'left')},{_get(_get(data, 'after', {}), 'top')}",
            f"size: {_get(_get(data, 'after', {}), 'width')}x{_get(_get(data, 'after', {}), 'height')}",
            (
                f"activated: {_get(data, 'activated')}"
                if data.get("action") == "onscreen"
                else f"foreground_restored: {_get(data, 'foreground_restored')}"
            ),
        ],
    )


@app_group.command("capture")
@click.option(
    "-o",
    "--output",
    required=True,
    type=click.Path(dir_okay=False, path_type=Path),
    help="Destination PNG path.",
)
@click.pass_context
def app_capture(ctx: click.Context, output: Path) -> None:
    """Capture the WeChat window to a PNG file."""
    if _root_dry_run(ctx):
        _run(
            ctx,
            "app.capture",
            lambda: {"dry_run": True, "would_capture": str(output)},
            lambda data: [f"dry-run: would capture to {data['would_capture']}"],
        )
        return
    _run(
        ctx,
        "app.capture",
        lambda: _capture_to(output),
        lambda data: [f"captured: {_get(data, 'path', output)}"],
    )


def _capture_to(output: Path) -> dict[str, Any]:
    img, info = _capture_readable()
    path = backend.save_png(img, output)
    return {
        "path": str(path),
        "width": info.width,
        "height": info.height,
        "sha256": backend.image_sha256(img),
    }


@app_group.command("doctor")
@click.pass_context
def app_doctor(ctx: click.Context) -> None:
    """Run window, capture, layout, OCR, config, and KB checks."""
    started = time.perf_counter()
    try:
        data = _call("app", ("doctor",))
    except backend.BackendError as exc:
        code = str(getattr(exc, "code", "internal_error") or "internal_error")
        exit_code = int(getattr(exc, "exit_code", 1) or 1)
        _emit_error("app.doctor", code, str(exc), exit_code, _use_json(ctx))
        return
    except Exception as exc:  # noqa: BLE001
        _emit_error("app.doctor", "internal_error", str(exc), 1, _use_json(ctx))
        return

    ready = bool(data.get("ok"))
    ready_for_send = bool(data.get("ready_for_send"))
    ready_for_reply = bool(data.get("ready_for_reply"))
    checks = _items(data, "checks")
    if _use_json(ctx):
        payload = {
            "ok": ready,
            "command": "app.doctor",
            "data": _redact_payload(_jsonable(data)),
            "meta": {"elapsed_ms": round((time.perf_counter() - started) * 1000, 1)},
        }
        if not ready:
            payload.update(
                {
                    "error": "not_ready",
                    "message": "One or more fatal checks failed; see data.checks.",
                    "exit_code": 3,
                }
            )
        click.echo(json.dumps(payload, ensure_ascii=False))
    else:
        for item in checks:
            click.echo(f"{'OK' if item.get('ok') else 'FAIL'} {item.get('check')}: {item.get('detail')}")
        click.echo(f"ready: {ready}")
        click.echo(f"ready_for_send: {ready_for_send}")
        click.echo(f"ready_for_reply: {ready_for_reply}")
    if not ready:
        raise SystemExit(3)


def _hotkey_state_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(base) / "cli-anything-wechat"


def _hotkey_pid() -> int | None:
    try:
        data = json.loads(
            (_hotkey_state_dir() / "hotkey.pid").read_text(encoding="utf-8")
        )
        pid = int(data.get("pid") or 0)
        return pid or None
    except (OSError, ValueError, TypeError):
        return None


def _pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = kernel32.OpenProcess(0x1000, False, int(pid))
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        return bool(ok and code.value == 259)
    finally:
        kernel32.CloseHandle(handle)


@cli.group("hotkey")
def hotkey_group() -> None:
    """Manage the global Ctrl+Shift+J toggle daemon."""


@hotkey_group.command("start")
@click.pass_context
def hotkey_start(ctx: click.Context) -> None:
    """Start the background hotkey daemon."""
    if _root_dry_run(ctx):
        _run(
            ctx,
            "hotkey.start",
            lambda: {"dry_run": True, "would_start": True},
            lambda data: ["dry-run: daemon not started"],
        )
        return
    pid = _hotkey_pid()
    if _pid_alive(pid):
        _run(
            ctx,
            "hotkey.start",
            lambda: {"running": True, "pid": pid, "already_running": True},
            lambda data: [f"already running: pid={data.get('pid')}"],
        )
        return
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    executable = str(pythonw if pythonw.is_file() else sys.executable)
    subprocess.Popen(
        [executable, "-m", "cli_anything.wechat.hotkey"],
        cwd=str(backend.upstream_home()),
        creationflags=0x08000000,
        close_fds=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    time.sleep(0.8)
    new_pid = _hotkey_pid()
    running = _pid_alive(new_pid)
    if not running:
        raise backend.SendFailed(
            "Hotkey daemon did not start; check "
            f"{_hotkey_state_dir() / 'hotkey.log'}"
        )
    _run(
        ctx,
        "hotkey.start",
        lambda: {"running": True, "pid": new_pid},
        lambda data: [f"started: pid={data.get('pid')} hotkey=Ctrl+Shift+J"],
    )


@hotkey_group.command("status")
@click.pass_context
def hotkey_status(ctx: click.Context) -> None:
    """Report whether the hotkey daemon is running."""
    pid = _hotkey_pid()
    _run(
        ctx,
        "hotkey.status",
        lambda: {"running": _pid_alive(pid), "pid": pid},
        lambda data: [
            f"running: {data.get('running')}",
            f"pid: {data.get('pid')}",
            "hotkey: Ctrl+Shift+J",
        ],
    )


@hotkey_group.command("stop")
@click.pass_context
def hotkey_stop(ctx: click.Context) -> None:
    """Stop the hotkey daemon."""
    pid = _hotkey_pid()
    if pid and _pid_alive(pid):
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
        time.sleep(0.4)
    _run(
        ctx,
        "hotkey.stop",
        lambda: {"running": _pid_alive(pid), "pid": pid},
        lambda data: [
            f"running: {data.get('running')}",
            f"pid: {data.get('pid')}",
        ],
    )


@hotkey_group.command("log")
@click.option("--lines", default=20, type=int, help="Number of trailing lines.")
@click.pass_context
def hotkey_log(ctx: click.Context, lines: int) -> None:
    """Show the trailing hotkey daemon log."""
    path = _hotkey_state_dir() / "hotkey.log"
    try:
        text = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        text = []
    tail = text[-max(1, int(lines)) :]
    _run(
        ctx,
        "hotkey.log",
        lambda: {"path": str(path), "lines": tail},
        lambda data: list(data.get("lines") or []),
    )


@cli.group("state")
def state_group() -> None:
    """Read the current chat, layout, and pending state."""


@state_group.command("snapshot")
@click.pass_context
def state_snapshot(ctx: click.Context) -> None:
    """Capture and parse the current WeChat state."""
    _run(
        ctx,
        "state.snapshot",
        lambda: _call("state", ("snapshot",)),
        lambda data: [
            f"active: {_get(data, 'active_title')}",
            f"bubbles: {len(_items(data, 'bubbles'))}",
            f"pending: {_get(_get(data, 'pending', {}), 'count', 0)}",
            f"warning: {_get(data, 'ocr_warning') or 'none'}",
        ],
    )


@state_group.command("layout")
@click.pass_context
def state_layout(ctx: click.Context) -> None:
    """Return only the calibrated layout numbers."""
    _run(
        ctx,
        "state.layout",
        lambda: _call("state", ("layout",)),
        lambda data: [
            f"{key}: {_get(data, key)}"
            for key in ("sidebar_w", "chat_start_x", "header_h", "input_h")
        ],
    )


@state_group.command("active")
@click.pass_context
def state_active(ctx: click.Context) -> None:
    """Return the active chat title and whitelist status."""
    _run(
        ctx,
        "state.active",
        lambda: _call("state", ("active",)),
        lambda data: [
            f"active: {_get(data, 'active_title', _get(data, 'title'))}",
            f"whitelisted: {_get(data, 'whitelisted')}",
        ],
    )


@cli.group("contacts")
def contacts_group() -> None:
    """List and open conversations."""


@contacts_group.command("list")
@click.pass_context
def contacts_list(ctx: click.Context) -> None:
    """List sidebar conversations."""
    _run(
        ctx,
        "contacts.list",
        lambda: _call("contacts", ("list_contacts",)),
        lambda data: [
            f"{index + 1}. {item.get('name')} unread={item.get('unread', False)}"
            for index, item in enumerate(_items(data, "contacts", "items"))
        ],
    )


@contacts_group.command("open")
@click.argument("name")
@click.pass_context
def contacts_open(ctx: click.Context, name: str) -> None:
    """Switch via OCR sidebar by default; UIA search needs allow_transient_focus=true."""
    if _root_dry_run(ctx):
        _run(
            ctx,
            "contacts.open",
            lambda: {"dry_run": True, "would_open": name},
            lambda data: [f"dry-run: would open {data['would_open']}"],
        )
        return
    _run(
        ctx,
        "contacts.open",
        lambda: _call("contacts", ("open_contact",), name),
        lambda data: [f"active: {_get(data, 'active_title', name)}"],
    )


@cli.group("messages")
def messages_group() -> None:
    """Read recent bubbles and pending incoming messages."""


@messages_group.command("list")
@click.option("--limit", default=20, show_default=True, type=click.IntRange(min=1))
@click.pass_context
def messages_list(ctx: click.Context, limit: int) -> None:
    """List the most recent bubbles."""
    _run(
        ctx,
        "messages.list",
        lambda: _call("messages", ("list_messages",), limit=limit),
        lambda data: [
            f"[{item.get('role')}] {item.get('text')}"
            for item in _items(data, "messages", "bubbles", "items")
        ],
    )


@messages_group.command("pending")
@click.pass_context
def messages_pending(ctx: click.Context) -> None:
    """Return only incoming messages that need a reply."""
    _run(
        ctx,
        "messages.pending",
        lambda: _call("messages", ("pending_messages",)),
        lambda data: [
            f"count: {_get(data, 'count')}",
            f"combined: {_get(data, 'combined')}",
        ],
    )


@cli.group("send")
def send_group() -> None:
    """Send text after strict target verification."""


@send_group.command("text")
@click.option("-t", "--target", required=True, help="Exact contact name.")
@click.option("--text", required=True, help="Message text.")
@click.option("--dry-run", "local_dry_run", is_flag=True, help="Validate without sending.")
@click.option("--allow-non-whitelist", is_flag=True, help="Explicitly allow a contact outside the whitelist.")
@click.option(
    "--foreground",
    is_flag=True,
    help="Opt-in foreground fallback; also requires allow_foreground_send=true in config.",
)
@click.pass_context
def send_text(
    ctx: click.Context,
    target: str,
    text: str,
    local_dry_run: bool,
    allow_non_whitelist: bool,
    foreground: bool,
) -> None:
    """Send a text message to an exact, whitelisted contact."""
    dry_run = local_dry_run or _root_dry_run(ctx)
    _run(
        ctx,
        "send.text",
        lambda: _call(
            "send",
            ("send_text",),
            target,
            text,
            dry_run=dry_run,
            allow_non_whitelist=allow_non_whitelist,
            foreground=foreground,
        ),
        lambda data: [
            "dry-run: message not sent"
            if data.get("dry_run")
            else f"sent: verified={data.get('verified')}",
            f"target: {data.get('target', target)}",
            f"text: {data.get('text', data.get('would_send', text))}",
        ],
    )


@send_group.command("file")
@click.option("-t", "--target", required=True, help="Exact contact name.")
@click.option(
    "--path",
    "file_path",
    required=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="File to send.",
)
@click.option("--dry-run", "local_dry_run", is_flag=True, help="Validate without sending.")
@click.option("--allow-non-whitelist", is_flag=True, help="Explicitly allow a contact outside the whitelist.")
@click.option(
    "--foreground",
    is_flag=True,
    help="Use the legacy foreground paste path instead of the hidden file dialog; also requires allow_foreground_send=true.",
)
@click.pass_context
def send_file(
    ctx: click.Context,
    target: str,
    file_path: Path,
    local_dry_run: bool,
    allow_non_whitelist: bool,
    foreground: bool,
) -> None:
    """Send one file, then verify it in the local database."""
    dry_run = local_dry_run or _root_dry_run(ctx)
    _run(
        ctx,
        "send.file",
        lambda: _call(
            "send",
            ("send_file",),
            target,
            file_path,
            dry_run=dry_run,
            allow_non_whitelist=allow_non_whitelist,
            foreground=foreground,
        ),
        lambda data: [
            "dry-run: file not sent"
            if data.get("dry_run")
            else f"sent: verified={data.get('verified')} via {data.get('verification')}",
            f"target: {data.get('target', target)}",
            f"file: {file_path}",
        ],
    )


@send_group.command("image")
@click.option("-t", "--target", required=True, help="Exact contact name.")
@click.option(
    "--path",
    "paths",
    required=True,
    multiple=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Image file; repeat --path for multiple images.",
)
@click.option("--dry-run", "local_dry_run", is_flag=True, help="Validate without sending.")
@click.option("--allow-non-whitelist", is_flag=True, help="Explicitly allow a contact outside the whitelist.")
@click.option(
    "--foreground",
    is_flag=True,
    help="Use the legacy foreground paste path instead of the hidden file dialog; also requires allow_foreground_send=true.",
)
@click.pass_context
def send_image(
    ctx: click.Context,
    target: str,
    paths: tuple[Path, ...],
    local_dry_run: bool,
    allow_non_whitelist: bool,
    foreground: bool,
) -> None:
    """Send one or more images, then verify them in the local database."""
    dry_run = local_dry_run or _root_dry_run(ctx)
    _run(
        ctx,
        "send.image",
        lambda: _call(
            "send",
            ("send_image",),
            target,
            list(paths),
            dry_run=dry_run,
            allow_non_whitelist=allow_non_whitelist,
            foreground=foreground,
        ),
        lambda data: [
            "dry-run: images not sent"
            if data.get("dry_run")
            else f"sent: verified={data.get('verified')} via {data.get('verification')}",
            f"target: {data.get('target', target)}",
            f"images: {len(paths)}",
        ],
    )


@cli.group("reply")
def reply_group() -> None:
    """Generate AI replies and optionally send them."""


@reply_group.command("draft")
@click.option("-t", "--target", required=True, help="Exact contact name.")
@click.option("--text", default=None, help="Incoming text; defaults to pending messages.")
@click.option("--allow-non-whitelist", is_flag=True, help="Explicitly allow a contact outside the whitelist.")
@click.pass_context
def reply_draft(
    ctx: click.Context,
    target: str,
    text: str | None,
    allow_non_whitelist: bool,
) -> None:
    """Generate a draft without sending it."""
    _run(
        ctx,
        "reply.draft",
        lambda: _call(
            "reply",
            ("draft",),
            target,
            text=text,
            allow_non_whitelist=allow_non_whitelist,
        ),
        lambda data: [
            f"target: {data.get('target', target)}",
            f"incoming: {data.get('incoming')}",
            f"draft: {data.get('draft')}",
        ],
    )


@reply_group.command("auto")
@click.option("-t", "--target", required=True, help="Exact contact name.")
@click.option("--dry-run", "local_dry_run", is_flag=True, help="Generate without sending.")
@click.option("--allow-non-whitelist", is_flag=True, help="Explicitly allow a contact outside the whitelist.")
@click.pass_context
def reply_auto(
    ctx: click.Context,
    target: str,
    local_dry_run: bool,
    allow_non_whitelist: bool,
) -> None:
    """Read pending messages, generate a reply, and send it."""
    dry_run = local_dry_run or _root_dry_run(ctx)
    _run(
        ctx,
        "reply.auto",
        lambda: _call(
            "reply",
            ("auto",),
            target,
            dry_run=dry_run,
            allow_non_whitelist=allow_non_whitelist,
        ),
        lambda data: [
            "dry-run: reply not sent"
            if data.get("dry_run")
            else f"sent: verified={data.get('verified')}",
            f"draft: {data.get('draft')}",
        ],
    )


@cli.group("kb")
def kb_group() -> None:
    """Manage the knowledge base."""


@kb_group.command("list")
@click.pass_context
def kb_list(ctx: click.Context) -> None:
    """List indexed documents."""
    _run(
        ctx,
        "kb.list",
        lambda: _call("kb", ("list_documents",)),
        lambda data: [
            f"{index + 1}. {item.get('name')} ({item.get('id')})"
            for index, item in enumerate(_items(data, "documents", "items"))
        ],
    )


@kb_group.command("add")
@click.argument("path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.pass_context
def kb_add(ctx: click.Context, path: Path) -> None:
    """Add a local file to the knowledge base."""
    if _root_dry_run(ctx):
        _run(
            ctx,
            "kb.add",
            lambda: {"dry_run": True, "would_add": str(path)},
            lambda data: [f"dry-run: would add {data['would_add']}"],
        )
        return
    _run(
        ctx,
        "kb.add",
        lambda: _call("kb", ("add",), str(path)),
        lambda data: [f"added: {data.get('name')} ({data.get('id')})"],
    )


@kb_group.command("search")
@click.argument("query")
@click.pass_context
def kb_search(ctx: click.Context, query: str) -> None:
    """Search the knowledge base."""
    _run(
        ctx,
        "kb.search",
        lambda: _call("kb", ("search",), query),
        lambda data: [
            f"mode: {data.get('mode')}",
            f"hits: {len(data.get('hits') or [])}",
            str(data.get("context") or ""),
        ],
    )


@kb_group.command("remove")
@click.argument("doc_id")
@click.pass_context
def kb_remove(ctx: click.Context, doc_id: str) -> None:
    """Remove a document through the recycle bin."""
    if _root_dry_run(ctx):
        _run(
            ctx,
            "kb.remove",
            lambda: {"dry_run": True, "would_remove": doc_id},
            lambda data: [f"dry-run: would remove {data['would_remove']}"],
        )
        return
    _run(
        ctx,
        "kb.remove",
        lambda: _call("kb", ("remove",), doc_id),
        lambda data: [f"removed: {data.get('name', doc_id)}"],
    )


@cli.group("daemon")
def daemon_group() -> None:
    """Control the upstream auto-reply daemon."""


@daemon_group.command("start")
@click.pass_context
def daemon_start(ctx: click.Context) -> None:
    """Start the daemon."""
    if _root_dry_run(ctx):
        _run(
            ctx,
            "daemon.start",
            lambda: {"dry_run": True, "would_start": True},
            lambda data: ["dry-run: daemon not started"],
        )
        return
    _run(
        ctx,
        "daemon.start",
        lambda: _call("daemon", ("start",)),
        lambda data: [f"started: pid={data.get('pid')}"],
    )


@daemon_group.command("stop")
@click.pass_context
def daemon_stop(ctx: click.Context) -> None:
    """Stop the daemon."""
    if _root_dry_run(ctx):
        _run(
            ctx,
            "daemon.stop",
            lambda: {"dry_run": True, "would_stop": True},
            lambda data: ["dry-run: daemon not stopped"],
        )
        return
    _run(
        ctx,
        "daemon.stop",
        lambda: _call("daemon", ("stop",)),
        lambda data: [f"stopped: {data.get('stopped')} pids={data.get('killed_pids')}"],
    )


@daemon_group.command("status")
@click.pass_context
def daemon_status(ctx: click.Context) -> None:
    """Report daemon status."""
    _run(
        ctx,
        "daemon.status",
        lambda: _call("daemon", ("status",)),
        lambda data: [f"running: {data.get('running')} pid={data.get('pid')}"],
    )


@daemon_group.command("logs")
@click.option("--limit", default=80, show_default=True, type=click.IntRange(min=1))
@click.pass_context
def daemon_logs(ctx: click.Context, limit: int) -> None:
    """Show recent daemon log lines."""
    _run(
        ctx,
        "daemon.logs",
        lambda: _call("daemon", ("logs",), limit=limit),
        lambda data: [str(line) for line in (data.get("lines") or [])],
    )


@cli.group("config")
def config_group() -> None:
    """Read and write wechat_config_dev.json."""


@config_group.command("show")
@click.pass_context
def config_show(ctx: click.Context) -> None:
    """Show the configuration with credentials redacted."""
    _run(
        ctx,
        "config.show",
        lambda: _call("config", ("show",)),
        lambda data: [json.dumps(backend.redact(data), ensure_ascii=False, indent=2)],
    )


@config_group.command("init")
@click.option("--force", is_flag=True, help="Overwrite an existing config file.")
@click.pass_context
def config_init(ctx: click.Context, force: bool) -> None:
    """Create a safe starter wechat_config_dev.json."""
    if _root_dry_run(ctx):
        _run(
            ctx,
            "config.init",
            lambda: {"dry_run": True, "would_create": str(backend.config_path())},
            lambda data: [f"dry-run: would create {data['would_create']}"],
        )
        return
    _run(
        ctx,
        "config.init",
        lambda: _call("config", ("init",), overwrite=force),
        lambda data: [f"created: {data.get('path')}"],
    )


@config_group.command("get")
@click.argument("key")
@click.pass_context
def config_get(ctx: click.Context, key: str) -> None:
    """Read one dotted configuration key."""
    _run(
        ctx,
        "config.get",
        lambda: _call("config", ("get_value",), key),
        lambda data: [
            json.dumps(_redact_key(key, _get(data, "value", data)), ensure_ascii=False)
        ],
    )


@config_group.command("set")
@click.argument("key")
@click.argument("value")
@click.pass_context
def config_set(ctx: click.Context, key: str, value: str) -> None:
    """Write one dotted configuration key."""
    if _root_dry_run(ctx):
        _run(
            ctx,
            "config.set",
            lambda: {"dry_run": True, "key": key, "would_set": _redact_key(key, value)},
            lambda data: [f"dry-run: would set {data['key']}"],
        )
        return
    _run(
        ctx,
        "config.set",
        lambda: _call("config", ("set_value",), key, value),
        lambda data: [f"updated: {data.get('key', key)}"],
    )


@config_group.command("path")
@click.pass_context
def config_path(ctx: click.Context) -> None:
    """Show the configuration file path."""
    _run(
        ctx,
        "config.path",
        lambda: _call("config", ("path",)),
        lambda data: [str(data.get("path", data)) if isinstance(data, dict) else str(data)],
    )


@cli.group("db")
def db_group() -> None:
    """Read the local WeChat 4.x database (history, images, files)."""


def _db_options(func):
    func = click.option(
        "--data-dir",
        type=click.Path(file_okay=False, path_type=Path),
        default=None,
        help="Folder containing account_keys.json and databases/.",
    )(func)
    func = click.option("--refresh", is_flag=True, help="Re-decrypt the latest databases and WAL.")(func)
    return func


@db_group.command("accounts")
@_db_options
@click.pass_context
def db_accounts(ctx: click.Context, data_dir: Path | None, refresh: bool) -> None:
    """List locally available accounts and keys."""
    _run(
        ctx,
        "db.accounts",
        lambda: _call("db", ("accounts",), data_dir=str(data_dir) if data_dir else None, refresh=refresh),
        lambda data: [
            f"{item.get('account')}: key={item.get('has_key')} dbs={item.get('decrypted_databases')}"
            for item in _items(data, "accounts")
        ],
    )


@db_group.command("sessions")
@click.option("--query", default=None, help="Filter by name, remark, or username.")
@click.option("--limit", default=20, show_default=True, type=click.IntRange(min=1))
@_db_options
@click.pass_context
def db_sessions(
    ctx: click.Context, query: str | None, limit: int, data_dir: Path | None, refresh: bool
) -> None:
    """Search chats from the local database."""
    _run(
        ctx,
        "db.sessions",
        lambda: _call(
            "db",
            ("sessions",),
            query=query,
            limit=limit,
            data_dir=str(data_dir) if data_dir else None,
            refresh=refresh,
        ),
        lambda data: [
            f"{item.get('name')} | group={item.get('is_group')} | {item.get('last_time')} | {item.get('summary')}"
            for item in _items(data, "sessions")
        ],
    )


@db_group.command("messages")
@click.option("--chat", required=True, help="Chat name or exact username.")
@click.option("--date", default="today", show_default=True, help="today | YYYY-MM-DD | all.")
@click.option("--days", type=click.IntRange(min=1), default=None)
@click.option("--start", default=None, help="ISO start time.")
@click.option("--end", default=None, help="ISO end time.")
@click.option("--limit", default=50, show_default=True, type=click.IntRange(min=1))
@click.option("--offset", default=0, show_default=True, type=click.IntRange(min=0))
@click.option("--include-raw", is_flag=True, help="Include raw database fields.")
@_db_options
@click.pass_context
def db_messages(
    ctx: click.Context,
    chat: str,
    date: str,
    days: int | None,
    start: str | None,
    end: str | None,
    limit: int,
    offset: int,
    include_raw: bool,
    data_dir: Path | None,
    refresh: bool,
) -> None:
    """Read exact history from the local database."""
    _run(
        ctx,
        "db.messages",
        lambda: _call(
            "db",
            ("messages",),
            chat,
            date=date,
            days=days,
            start=start,
            end=end,
            limit=limit,
            offset=offset,
            include_raw=include_raw,
            data_dir=str(data_dir) if data_dir else None,
            refresh=refresh,
        ),
        lambda data: [
            f"[{item.get('time')}] {item.get('sender')}: {item.get('text')}"
            for item in _items(data, "messages")
        ],
    )


@db_group.command("media")
@click.option("--chat", required=True, help="Chat name or exact username.")
@click.option("--output-dir", required=True, type=click.Path(file_okay=False, path_type=Path))
@click.option("--kind", type=click.Choice(["all", "image", "file"]), default="all", show_default=True)
@click.option("--date", default="today", show_default=True, help="today | YYYY-MM-DD | all.")
@click.option("--days", type=click.IntRange(min=1), default=None)
@click.option("--start", default=None, help="ISO start time.")
@click.option("--end", default=None, help="ISO end time.")
@click.option("--overwrite", is_flag=True, help="Replace existing files instead of numbering them.")
@_db_options
@click.pass_context
def db_media(
    ctx: click.Context,
    chat: str,
    output_dir: Path,
    kind: str,
    date: str,
    days: int | None,
    start: str | None,
    end: str | None,
    overwrite: bool,
    data_dir: Path | None,
    refresh: bool,
) -> None:
    """Export original images/files from the local database."""
    if _root_dry_run(ctx):
        _run(
            ctx,
            "db.media",
            lambda: {"dry_run": True, "chat": chat, "would_export_to": str(output_dir)},
            lambda data: [f"dry-run: would export {data['chat']} to {data['would_export_to']}"],
        )
        return
    _run(
        ctx,
        "db.media",
        lambda: _call(
            "db",
            ("media",),
            chat,
            str(output_dir),
            kind=kind,
            date=date,
            days=days,
            start=start,
            end=end,
            overwrite=overwrite,
            data_dir=str(data_dir) if data_dir else None,
            refresh=refresh,
        ),
        lambda data: [
            f"exported: {data.get('exported')} missing: {data.get('missing')}",
            f"output: {data.get('output_dir')}",
        ],
    )


@db_group.command("contacts")
@click.option("--query", required=True, help="Name, remark, or username fragment.")
@_db_options
@click.pass_context
def db_contacts(ctx: click.Context, query: str, data_dir: Path | None, refresh: bool) -> None:
    """Search contacts in the local database."""
    _run(
        ctx,
        "db.contacts",
        lambda: _call("db", ("contacts",), query, data_dir=str(data_dir) if data_dir else None),
        lambda data: [
            f"{item.get('name')} ({item.get('username')})"
            for item in _items(data, "contacts")
        ],
    )


@db_group.command("group-members")
@click.option("--chat", required=True, help="Group name or exact chatroom id.")
@_db_options
@click.pass_context
def db_group_members(ctx: click.Context, chat: str, data_dir: Path | None, refresh: bool) -> None:
    """List group members from the local database."""
    _run(
        ctx,
        "db.group_members",
        lambda: _call("db", ("group_members",), chat, data_dir=str(data_dir) if data_dir else None),
        lambda data: [
            f"{item.get('display_name') or item.get('nick_name') or item.get('username')}"
            for item in _items(data, "members")
        ],
    )


@db_group.command("doctor")
@_db_options
@click.pass_context
def db_doctor(ctx: click.Context, data_dir: Path | None, refresh: bool) -> None:
    """Check the local database data dir and wchat-core install."""
    started = time.perf_counter()
    try:
        data = _call("db", ("doctor",), data_dir=str(data_dir) if data_dir else None)
    except backend.BackendError as exc:
        code = str(getattr(exc, "code", "internal_error") or "internal_error")
        exit_code = int(getattr(exc, "exit_code", 1) or 1)
        _emit_error("db.doctor", code, str(exc), exit_code, _use_json(ctx))
        return
    except Exception as exc:  # noqa: BLE001
        _emit_error("db.doctor", "internal_error", str(exc), 1, _use_json(ctx))
        return

    ready = bool(data.get("ok"))
    checks = _items(data, "checks")
    if _use_json(ctx):
        payload = {
            "ok": ready,
            "command": "db.doctor",
            "data": _redact_payload(_jsonable(data)),
            "meta": {"elapsed_ms": round((time.perf_counter() - started) * 1000, 1)},
        }
        if not ready:
            payload.update(
                {
                    "error": "db_unavailable",
                    "message": "Local WeChat database is not ready; see data.checks.",
                    "exit_code": 4,
                }
            )
        click.echo(json.dumps(payload, ensure_ascii=False))
    else:
        for item in checks:
            click.echo(f"{'OK' if item.get('ok') else 'FAIL'} {item.get('check')}: {item.get('detail')}")
        click.echo(f"ready: {ready}")
    if not ready:
        raise SystemExit(4)


@cli.command("repl")
@click.pass_context
def repl(ctx: click.Context) -> None:
    """Start the interactive REPL."""
    global _REPL_MODE
    _REPL_MODE = True
    skin = ReplSkin("wechat", version=__version__)
    skin.print_banner()
    commands = {
        "app status": "Check the WeChat window",
        "app capture -o PATH": "Save a window screenshot",
        "state snapshot": "Read active chat and pending messages",
        "contacts list": "List conversations",
        "messages pending": "Show unreplied incoming messages",
        "send text -t NAME --text TEXT": "Send after strict target checks",
        "reply draft -t NAME": "Generate an AI draft",
        "kb search QUERY": "Search the knowledge base",
        "daemon status": "Check the auto-reply daemon",
        "config path": "Show the config file",
        "help": "Show this help",
        "exit": "Leave the REPL",
    }
    prompt_session = skin.create_prompt_session()
    root = ctx.find_root()
    while True:
        try:
            line = skin.get_input(
                prompt_session,
                project_name=str(root.obj.get("home") or "wechat"),
            )
        except (EOFError, KeyboardInterrupt):
            break
        command = line.strip()
        if not command:
            continue
        if command.lower() in {"exit", "quit"}:
            break
        if command.lower() == "help":
            skin.help(commands)
            continue
        args: list[str] = []
        if root.obj.get("use_json"):
            args.append("--json")
        if root.obj.get("home"):
            args.extend(["--home", str(root.obj["home"])])
        if root.obj.get("dry_run"):
            args.append("--dry-run")
        if root.obj.get("restore"):
            args.append("--restore")
        if root.obj.get("offscreen"):
            args.append("--offscreen")
        args.extend(_split_command(command))
        try:
            cli.main(args, prog_name="cli-anything-wechat", standalone_mode=False)
        except click.ClickException as exc:
            skin.error(exc.format_message())
        except SystemExit as exc:
            if exc.code not in (0, None):
                skin.error(f"Command failed: {command}")
        except Exception as exc:  # pragma: no cover - interactive boundary
            skin.error(str(exc))
    skin.print_goodbye()


def main() -> None:
    """Console script entry point."""
    _force_utf8()
    use_json = "--json" in sys.argv[1:]
    try:
        cli(standalone_mode=False)
    except click.exceptions.Exit as exc:
        raise SystemExit(exc.exit_code) from exc
    except click.UsageError as exc:
        if use_json:
            click.echo(
                json.dumps(
                    {
                        "ok": False,
                        "command": "cli",
                        "error": "usage_error",
                        "message": exc.format_message(),
                        "exit_code": 64,
                    },
                    ensure_ascii=False,
                )
            )
        else:
            exc.show()
        raise SystemExit(64) from exc
    except click.ClickException as exc:
        if use_json:
            click.echo(
                json.dumps(
                    {
                        "ok": False,
                        "command": "cli",
                        "error": "usage_error",
                        "message": exc.format_message(),
                        "exit_code": 64,
                    },
                    ensure_ascii=False,
                )
            )
        else:
            exc.show()
        raise SystemExit(exc.exit_code) from exc


def _split_command(command: str) -> list[str]:
    """Split a REPL line without eating Windows backslashes."""
    tokens = shlex.split(command, posix=False)
    cleaned = []
    for token in tokens:
        if len(token) >= 2 and token[0] == token[-1] and token[0] in {'"', "'"}:
            token = token[1:-1]
        cleaned.append(token)
    return cleaned


if __name__ == "__main__":
    main()
