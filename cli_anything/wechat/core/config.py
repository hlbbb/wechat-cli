"""Configuration read/write commands."""

from __future__ import annotations

import json
from typing import Any

from cli_anything.wechat.utils import wechat_backend as backend


def _parts(key: str) -> list[str]:
    parts = str(key).split(".")
    if not parts or any(not part for part in parts):
        raise backend.ConfigInvalid(f"Invalid configuration key: {key}")
    return parts


def _parse(value: str) -> Any:
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return value
    if isinstance(parsed, (bool, int, float, list, dict)):
        return parsed
    return value


def show() -> dict[str, Any]:
    """Return the full configuration with credentials masked."""
    return backend.redact(backend.load_config())


def get_value(key: str) -> dict[str, Any]:
    """Read a value by dot-separated path."""
    node: Any = backend.load_config()
    for part in _parts(key):
        if not isinstance(node, dict) or part not in node:
            raise backend.ConfigMissing(f"Configuration key not found: {key}")
        node = node[part]
    return {"key": key, "value": node}


def set_value(key: str, value: str) -> dict[str, Any]:
    """Write a JSON-parsed value by dot-separated path."""
    parts = _parts(key)
    data = backend.load_config()
    node: Any = data
    for part in parts[:-1]:
        child = node.get(part)
        if child is None:
            child = {}
            node[part] = child
        if not isinstance(child, dict):
            raise backend.ConfigInvalid(f"Configuration path is not an object: {key}")
        node = child
    parsed = _parse(value)
    if parts[-1] in {"whitelist", "blacklist"}:
        if not isinstance(parsed, list) or any(not isinstance(item, str) for item in parsed):
            raise ValueError(f"{parts[-1]} must be a JSON array of strings")
    node[parts[-1]] = parsed
    saved = backend.save_config(data)
    return {"path": str(saved), "key": key, "value": parsed}


def path() -> dict[str, Any]:
    """Return the configuration file path and whether it exists."""
    config_path = backend.config_path()
    return {"path": str(config_path), "exists": config_path.is_file()}


def init(overwrite: bool = False) -> dict[str, Any]:
    """Create a safe starter config from the shipped template."""
    return backend.init_config(overwrite=overwrite)
