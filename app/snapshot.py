"""Atomic snapshot creation, validation, manifest hashing, and outbox publishing."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any
import hashlib
import json
import os
import shutil
import tarfile

from app.config import BackupConfig, GameConfig, PathsConfig

EXCLUDED_DIRS = frozenset({
    "logs",
    "cache",
    "libraries",
    "versions",
    "crash-reports",
    ".git",
    "__pycache__",
})

EXCLUDED_FILENAMES = frozenset({
    "rclone.conf",
    "admin.token",
    ".env",
    "session.lock",
})

EXCLUDED_SUFFIXES = (
    ".jar",
    ".tmp",
    ".part",
    ".pid",
)


class SnapshotError(RuntimeError):
    """Raised when snapshot preflight, creation, or validation fails."""


def make_backup_id(now: datetime | None = None) -> str:
    dt = now or datetime.now(timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H%M%SZ")


def should_exclude(rel_path: Path) -> bool:
    for part in rel_path.parts[:-1]:
        if part in EXCLUDED_DIRS:
            return True
    name = rel_path.name
    if name in EXCLUDED_DIRS or name in EXCLUDED_FILENAMES:
        return True
    if name.startswith(".env.") or name.endswith(EXCLUDED_SUFFIXES):
        return True
    return False


def iter_backup_files(server_dir: Path) -> list[tuple[Path, Path]]:
    """Return sorted list of (absolute_path, relative_path) to include in archive."""
    items: list[tuple[Path, Path]] = []
    for root, dirs, files in os.walk(server_dir):
        root_path = Path(root)
        dirs[:] = sorted(d for d in dirs if d not in EXCLUDED_DIRS)
        for fname in sorted(files):
            full = root_path / fname
            rel = full.relative_to(server_dir)
            if should_exclude(rel):
                continue
            if full.is_symlink() or not full.is_file():
                continue
            items.append((full, rel))
    return items


def estimate_archive_bytes(files: list[tuple[Path, Path]]) -> int:
    """Conservative compressed archive size estimate (60% of raw bytes)."""
    raw = sum(p.stat().st_size for p, _ in files if p.exists())
    return max(1024 * 1024, int(raw * 0.6))


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def fsync_file(path: Path) -> None:
    with path.open("r+b") as f:
        os.fsync(f.fileno())


def fsync_dir(path: Path) -> None:
    if os.name == "nt":
        return
    fd = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def check_free_space(target_dir: Path, required_free_after: int) -> int:
    """Return current free bytes or raise SnapshotError if below threshold."""
    target = target_dir
    while not target.exists() and target != target.parent:
        target = target.parent
    free = shutil.disk_usage(target).free
    if free < required_free_after:
        raise SnapshotError(
            f"Insufficient free disk space: {free} bytes free, need at least {required_free_after} bytes"
        )
    return free


def recover_interrupted_work(outbox_dir: Path) -> int:
    """Remove stale temporary staging directories left by an interrupted snapshot."""
    if not outbox_dir.exists():
        return 0
    removed = 0
    for child in outbox_dir.iterdir():
        if child.is_dir() and child.name.startswith(".tmp-"):
            shutil.rmtree(child, ignore_errors=True)
            removed += 1
    return removed


def validate_archive(archive_path: Path) -> int:
    """Verify tar.gz readability and reject unsafe paths/links. Returns member count."""
    count = 0
    with tarfile.open(archive_path, "r:gz") as tf:
        for member in tf.getmembers():
            name = member.name
            if name.startswith("/") or name.startswith("\\") or ".." in Path(name).parts:
                raise SnapshotError(f"Unsafe path in archive: {name}")
            if member.issym() or member.islnk() or member.isdev():
                raise SnapshotError(f"Disallowed link/device member in archive: {name}")
            count += 1
    if count == 0:
        raise SnapshotError("Archive is empty")
    return count


def create_snapshot(
    paths: PathsConfig,
    game: GameConfig,
    backup_cfg: BackupConfig,
    *,
    reason: str = "manual",
    backup_id: str | None = None,
) -> dict[str, Any]:
    """Create a validated tar.gz snapshot and atomically publish into outbox_dir.

    Raises SnapshotError on insufficient disk space, empty source, or validation failure.
    """
    server_dir = paths.server_dir
    outbox_dir = paths.outbox_dir
    outbox_dir.mkdir(parents=True, exist_ok=True)
    recover_interrupted_work(outbox_dir)

    if not server_dir.is_dir():
        raise SnapshotError(f"Server directory does not exist: {server_dir}")

    files = iter_backup_files(server_dir)
    if not files:
        raise SnapshotError("No backupable files found in server directory")

    est_bytes = estimate_archive_bytes(files)
    check_free_space(outbox_dir, backup_cfg.min_free_bytes + est_bytes)

    now = datetime.now(timezone.utc).replace(microsecond=0)
    bid = backup_id or make_backup_id(now)
    final_dir = outbox_dir / bid
    # Avoid colliding with an existing backup folder from the same second.
    suffix = 1
    while final_dir.exists():
        bid = f"{make_backup_id(now)}-{suffix}"
        final_dir = outbox_dir / bid
        suffix += 1

    tmp_dir = outbox_dir / f".tmp-{bid}"
    if tmp_dir.exists():
        shutil.rmtree(tmp_dir)
    tmp_dir.mkdir(parents=True, exist_ok=False)

    archive_name = f"{bid}.tar.gz"
    archive_path = tmp_dir / archive_name
    manifest_path = tmp_dir / "manifest.json"

    try:
        with tarfile.open(archive_path, "w:gz", compresslevel=3) as tf:
            for idx, (abs_path, rel_path) in enumerate(files):
                # Re-check actual free space periodically during creation.
                if idx % 25 == 0:
                    check_free_space(outbox_dir, backup_cfg.min_free_bytes)
                tf.add(abs_path, arcname=rel_path.as_posix(), recursive=False)

        check_free_space(outbox_dir, backup_cfg.min_free_bytes)
        validate_archive(archive_path)

        size_bytes = archive_path.stat().st_size
        digest = sha256_file(archive_path)
        manifest: dict[str, Any] = {
            "backup_id": bid,
            "created_at": now.isoformat().replace("+00:00", "Z"),
            "reason": reason,
            "paper_build": game.paper_build,
            "world_name": game.world_name,
            "archive_name": archive_name,
            "archive_size": size_bytes,
            "sha256": digest,
            "file_count": len(files),
        }
        manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")

        fsync_file(archive_path)
        fsync_file(manifest_path)
        fsync_dir(tmp_dir)

        os.replace(tmp_dir, final_dir)
        fsync_dir(outbox_dir)
        return manifest
    except Exception:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise
