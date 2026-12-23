"""Local admin CLI for offline validation, safe extraction, staging, swap, and rollback."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import argparse
import hashlib
import json
import os
import shutil
import sys
import tarfile

from app.config import load_config


class RestoreError(RuntimeError):
    """Raised when a backup archive fails checksum, safety, or world metadata validation."""


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_manifest_and_hash(archive_path: Path, manifest_path: Path) -> dict:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    expected = str(manifest.get("sha256", "")).lower()
    if not expected:
        raise RestoreError("Manifest is missing sha256")
    actual = sha256_file(archive_path).lower()
    if actual != expected:
        raise RestoreError(f"Checksum mismatch: expected {expected}, got {actual}")
    return manifest


def safe_extract_archive(
    archive_path: Path,
    dest_dir: Path,
    *,
    max_extracted_bytes: int = 8 * 1024 * 1024 * 1024,  # 8 GiB safety cap
) -> int:
    """Safely extract tar.gz rejecting traversal, absolute paths, links, and oversized content."""
    dest_root = dest_dir.resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    total_bytes = 0
    count = 0

    with tarfile.open(archive_path, "r:gz") as tf:
        for member in tf.getmembers():
            raw_name = member.name
            if raw_name.startswith("/") or raw_name.startswith("\\") or ".." in Path(raw_name).parts:
                raise RestoreError(f"Refusing unsafe path in archive: {raw_name}")
            if member.issym() or member.islnk() or member.isdev():
                raise RestoreError(f"Refusing link or device node in archive: {raw_name}")

            target = (dest_root / raw_name).resolve()
            if dest_root not in target.parents and target != dest_root:
                raise RestoreError(f"Path escapes staging directory: {raw_name}")

            total_bytes += max(0, member.size)
            if total_bytes > max_extracted_bytes:
                raise RestoreError(
                    f"Extracted size exceeds limit ({max_extracted_bytes} bytes)"
                )

            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                src = tf.extractfile(member)
                if src is None:
                    raise RestoreError(f"Could not extract file: {raw_name}")
                with src, target.open("wb") as out:
                    shutil.copyfileobj(src, out)
                count += 1
    return count


def verify_world_structure(staged_dir: Path, world_name: str = "world") -> None:
    world_dir = staged_dir / world_name
    if not world_dir.is_dir():
        raise RestoreError(f"Staged backup missing world directory: {world_name}")
    if not (world_dir / "level.dat").is_file():
        raise RestoreError(f"Staged backup missing {world_name}/level.dat")
    if not (staged_dir / "server.properties").is_file():
        raise RestoreError("Staged backup missing server.properties")


def stage_and_swap(
    archive_path: Path,
    manifest_path: Path,
    server_dir: Path,
    *,
    restore_marker: Path | None = None,
    max_extracted_bytes: int = 8 * 1024 * 1024 * 1024,
) -> Path:
    """Validate, stage, and swap live server directory while preserving rollback copy."""
    manifest = verify_manifest_and_hash(archive_path, manifest_path)
    world_name = str(manifest.get("world_name", "world"))

    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    parent = server_dir.parent
    staging_dir = parent / f".restore-stage-{ts}"
    rollback_dir = parent / f"{server_dir.name}.rollback-{ts}"

    if restore_marker is not None:
        restore_marker.parent.mkdir(parents=True, exist_ok=True)
        restore_marker.write_text(f"restore started {ts}\n", encoding="utf-8")

    try:
        safe_extract_archive(archive_path, staging_dir, max_extracted_bytes=max_extracted_bytes)
        verify_world_structure(staging_dir, world_name=world_name)

        # Preserve binaries (paper.jar, eula.txt, etc.) from existing server_dir if present.
        if server_dir.is_dir():
            for fname in os.listdir(server_dir):
                src = server_dir / fname
                dst = staging_dir / fname
                if src.is_file() and fname.endswith(".jar") and not dst.exists():
                    shutil.copy2(src, dst)

            os.replace(server_dir, rollback_dir)
        os.replace(staging_dir, server_dir)

        if restore_marker is not None:
            restore_marker.unlink(missing_ok=True)
        return rollback_dir
    except Exception:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate and restore a UNO Q Minecraft backup locally")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_verify = sub.add_parser("verify", help="Verify checksum and safe archive structure only")
    p_verify.add_argument("archive", type=Path)
    p_verify.add_argument("manifest", type=Path)

    p_stage = sub.add_parser("stage", help="Verify and extract into a staging directory")
    p_stage.add_argument("archive", type=Path)
    p_stage.add_argument("manifest", type=Path)
    p_stage.add_argument("dest", type=Path)

    p_swap = sub.add_parser("swap", help="Verify, stage, and swap into live server_dir (keeps rollback)")
    p_swap.add_argument("archive", type=Path)
    p_swap.add_argument("manifest", type=Path)
    p_swap.add_argument("--config", type=Path, default=None)
    p_swap.add_argument("--confirm", action="store_true", help="Confirm server is stopped and ready to swap")

    args = parser.parse_args(argv)
    if args.cmd == "verify":
        manifest = verify_manifest_and_hash(args.archive, args.manifest)
        print(f"OK: {manifest.get('backup_id')} SHA-256 verified")
        return 0
    if args.cmd == "stage":
        manifest = verify_manifest_and_hash(args.archive, args.manifest)
        count = safe_extract_archive(args.archive, args.dest)
        verify_world_structure(args.dest, world_name=str(manifest.get("world_name", "world")))
        print(f"OK: extracted {count} files to {args.dest}")
        return 0
    if args.cmd == "swap":
        if not args.confirm:
            print("Refusing swap without --confirm (stop uno-host service first).", file=sys.stderr)
            return 2
        cfg = load_config(args.config)
        rollback = stage_and_swap(
            args.archive,
            args.manifest,
            cfg.paths.server_dir,
            restore_marker=cfg.paths.restore_marker,
        )
        print(f"OK: swapped live server_dir. Previous copy preserved at: {rollback}")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
