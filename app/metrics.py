"""System metrics (RAM, free disk, uptime) and backup age calculations."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any
import os
import shutil


def read_memory_mb() -> dict[str, int | None]:
    """Read memory totals from /proc/meminfo on Linux; graceful fallback elsewhere."""
    meminfo = Path("/proc/meminfo")
    if not meminfo.exists():
        return {"total_mb": None, "available_mb": None, "used_mb": None}
    try:
        vals: dict[str, int] = {}
        for line in meminfo.read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0].endswith(":"):
                vals[parts[0][:-1]] = int(parts[1])  # kB
        total_kb = vals.get("MemTotal")
        avail_kb = vals.get("MemAvailable", vals.get("MemFree"))
        if total_kb is None or avail_kb is None:
            return {"total_mb": None, "available_mb": None, "used_mb": None}
        total_mb = total_kb // 1024
        avail_mb = avail_kb // 1024
        return {
            "total_mb": total_mb,
            "available_mb": avail_mb,
            "used_mb": max(0, total_mb - avail_mb),
        }
    except OSError:
        return {"total_mb": None, "available_mb": None, "used_mb": None}


def read_disk_bytes(path: Path) -> dict[str, int | None]:
    """Read disk usage for the filesystem holding `path`."""
    target = path
    while not target.exists() and target != target.parent:
        target = target.parent
    try:
        usage = shutil.disk_usage(target)
        return {
            "total_bytes": usage.total,
            "used_bytes": usage.used,
            "free_bytes": usage.free,
        }
    except OSError:
        return {"total_bytes": None, "used_bytes": None, "free_bytes": None}


def read_uptime_sec() -> float | None:
    uptime = Path("/proc/uptime")
    if not uptime.exists():
        return None
    try:
        first = uptime.read_text(encoding="utf-8").split()[0]
        return round(float(first), 1)
    except (OSError, ValueError, IndexError):
        return None


def parse_iso_age_sec(iso_ts: str | None) -> int | None:
    if not iso_ts:
        return None
    try:
        dt = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
        now = datetime.now(timezone.utc)
        return max(0, int((now - dt).total_seconds()))
    except ValueError:
        return None


def collect_metrics(
    server_dir: Path,
    *,
    last_verified_backup: dict[str, Any] | None,
    last_local_backup: dict[str, Any] | None,
    overdue_sec: int,
    player_count: int | None,
) -> dict[str, Any]:
    verified_ts = last_verified_backup["verified_at"] if last_verified_backup else None
    local_ts = last_local_backup["created_at"] if last_local_backup else None
    verified_age = parse_iso_age_sec(verified_ts)
    local_age = parse_iso_age_sec(local_ts)
    overdue = verified_age is not None and verified_age > overdue_sec
    return {
        "memory": read_memory_mb(),
        "disk": read_disk_bytes(server_dir),
        "uptime_sec": read_uptime_sec(),
        "pid": os.getpid(),
        "player_count": player_count,
        "last_verified_backup_at": verified_ts,
        "last_verified_backup_age_sec": verified_age,
        "last_local_backup_at": local_ts,
        "last_local_backup_age_sec": local_age,
        "backup_overdue": overdue,
    }
