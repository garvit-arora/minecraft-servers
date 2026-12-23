"""Safe readers and writers for Minecraft server.properties and whitelist.json."""

from __future__ import annotations

from pathlib import Path
from typing import Any
import hashlib
import json
import os
import re
import uuid

USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{3,16}$")

# Strictly allowlisted editable keys in server.properties.
EDITABLE_PROPERTIES: dict[str, str] = {
    "motd": "str",
    "online-mode": "bool",
    "white-list": "bool",
    "enforce-whitelist": "bool",
    "pvp": "bool",
    "allow-flight": "bool",
    "difficulty": "enum:peaceful,easy,normal,hard",
    "gamemode": "enum:survival,creative,adventure,spectator",
    "max-players": "int:1:100",
    "view-distance": "int:2:16",
    "simulation-distance": "int:2:16",
    "server-port": "int:1024:65535",
}


def offline_uuid(username: str) -> str:
    """Compute Minecraft's standard deterministic offline-mode UUIDv3 for a username."""
    raw = hashlib.md5(f"OfflinePlayer:{username}".encode("utf-8")).digest()
    b = bytearray(raw)
    b[6] = (b[6] & 0x0F) | 0x30  # version 3
    b[8] = (b[8] & 0x3F) | 0x80  # RFC 4122 variant
    return str(uuid.UUID(bytes=bytes(b)))


def validate_username(username: str) -> str:
    cleaned = username.strip()
    if not USERNAME_RE.fullmatch(cleaned):
        raise ValueError("Username must be 3-16 characters (letters, numbers, underscore only)")
    return cleaned


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp-{os.getpid()}"
    with tmp.open("w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


# --- server.properties ---

def read_server_properties(server_dir: Path) -> dict[str, str]:
    path = server_dir / "server.properties"
    if not path.is_file():
        return {}
    props: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        props[k.strip()] = v.strip()
    return props


def get_editable_settings(server_dir: Path) -> dict[str, Any]:
    props = read_server_properties(server_dir)
    out: dict[str, Any] = {}
    for key, spec in EDITABLE_PROPERTIES.items():
        raw = props.get(key)
        if raw is None:
            continue
        if spec == "bool":
            out[key] = raw.lower() == "true"
        elif spec.startswith("int:"):
            try:
                out[key] = int(raw)
            except ValueError:
                out[key] = raw
        else:
            out[key] = raw
    return out


def validate_setting_value(key: str, value: Any) -> str:
    if key not in EDITABLE_PROPERTIES:
        raise ValueError(f"Setting '{key}' is not editable")
    spec = EDITABLE_PROPERTIES[key]
    if spec == "bool":
        if not isinstance(value, bool):
            raise ValueError(f"Setting '{key}' must be a boolean")
        return "true" if value else "false"
    if spec == "str":
        s = str(value).replace("\r", "").replace("\n", " ").strip()
        if len(s) > 120:
            raise ValueError(f"Setting '{key}' must be <= 120 characters")
        return s
    if spec.startswith("enum:"):
        allowed = set(spec.split(":", 1)[1].split(","))
        s = str(value).strip().lower()
        if s not in allowed:
            raise ValueError(f"Setting '{key}' must be one of: {', '.join(sorted(allowed))}")
        return s
    if spec.startswith("int:"):
        _, lo_s, hi_s = spec.split(":")
        lo, hi = int(lo_s), int(hi_s)
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"Setting '{key}' must be an integer")
        if value < lo or value > hi:
            raise ValueError(f"Setting '{key}' must be between {lo} and {hi}")
        return str(value)
    raise ValueError(f"Unsupported spec for '{key}'")


def update_server_properties(server_dir: Path, updates: dict[str, Any]) -> dict[str, Any]:
    """Validate and atomically update allowlisted keys in server.properties."""
    path = server_dir / "server.properties"
    validated: dict[str, str] = {k: validate_setting_value(k, v) for k, v in updates.items()}

    existing_lines: list[str] = []
    if path.is_file():
        existing_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()

    seen: set[str] = set()
    new_lines: list[str] = []
    for raw in existing_lines:
        stripped = raw.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            k, _ = stripped.split("=", 1)
            key = k.strip()
            if key in validated:
                new_lines.append(f"{key}={validated[key]}")
                seen.add(key)
                continue
        new_lines.append(raw)

    for key, val in validated.items():
        if key not in seen:
            new_lines.append(f"{key}={val}")

    _atomic_write_text(path, "\n".join(new_lines) + "\n")
    return get_editable_settings(server_dir)


# --- whitelist.json ---

def read_whitelist(server_dir: Path) -> list[dict[str, str]]:
    path = server_dir / "whitelist.json"
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            return []
        return [
            {"uuid": str(item.get("uuid", "")), "name": str(item.get("name", ""))}
            for item in data
            if isinstance(item, dict) and item.get("name")
        ]
    except (OSError, json.JSONDecodeError):
        return []


def add_whitelist_entry(server_dir: Path, username: str) -> list[dict[str, str]]:
    name = validate_username(username)
    entries = read_whitelist(server_dir)
    if any(e["name"].lower() == name.lower() for e in entries):
        return entries
    entries.append({"uuid": offline_uuid(name), "name": name})
    entries.sort(key=lambda e: e["name"].lower())
    _atomic_write_text(server_dir / "whitelist.json", json.dumps(entries, indent=2) + "\n")
    return entries


def remove_whitelist_entry(server_dir: Path, username: str) -> list[dict[str, str]]:
    name = validate_username(username)
    entries = read_whitelist(server_dir)
    filtered = [e for e in entries if e["name"].lower() != name.lower()]
    if len(filtered) != len(entries):
        _atomic_write_text(server_dir / "whitelist.json", json.dumps(filtered, indent=2) + "\n")
    return filtered
