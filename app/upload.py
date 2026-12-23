"""Independent Google Drive uploader using rclone, checksum verification, and receipts.

Runs as the separate `uno-upload` user so Drive credentials stay isolated from the
controller and Minecraft server. Communicates completion exclusively via atomic
receipt JSON files so only the controller writes SQLite.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
import argparse
import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys

from app.config import AppConfig, load_config

log = logging.getLogger("uno-upload")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def utc_now_ts() -> float:
    return datetime.now(timezone.utc).timestamp()


def write_atomic_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp-{os.getpid()}"
    with tmp.open("w", encoding="utf-8") as f:
        f.write(json.dumps(data, indent=2, sort_keys=True) + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def read_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def next_retry_delay(attempts: int, schedule: tuple[int, ...]) -> int:
    if not schedule:
        return 3600
    idx = min(max(0, attempts - 1), len(schedule) - 1)
    return schedule[idx]


def run_rclone_cmd(
    rclone_config: Path,
    args: list[str],
    *,
    rclone_bin: str = "rclone",
    timeout: int = 1800,
) -> subprocess.CompletedProcess[str]:
    cmd = [rclone_bin, "--config", str(rclone_config), *args]
    return subprocess.run(cmd, text=True, capture_output=True, timeout=timeout, check=False)


def stream_rclone_sha256(
    rclone_config: Path,
    remote_file: str,
    *,
    rclone_bin: str = "rclone",
    timeout: int = 1800,
) -> str:
    """Stream remote archive via `rclone cat` and compute SHA-256 without writing to disk."""
    cmd = [rclone_bin, "--config", str(rclone_config), "cat", remote_file]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdout is not None
    h = hashlib.sha256()
    try:
        for chunk in iter(lambda: proc.stdout.read(1024 * 1024), b""):
            h.update(chunk)
        _, stderr = proc.communicate(timeout=timeout)
    except Exception:
        proc.kill()
        proc.wait()
        raise
    if proc.returncode != 0:
        err_msg = stderr.decode("utf-8", errors="ignore").strip()
        raise RuntimeError(f"rclone cat failed ({proc.returncode}): {err_msg}")
    return h.hexdigest()


def select_backups_to_keep(
    verified_ids_newest_first: list[str],
    *,
    keep_recent: int,
    keep_daily: int,
    min_remote_keep: int,
) -> set[str]:
    """Keep `keep_recent` newest + one per calendar day for `keep_daily` days (deduplicated)."""
    if len(verified_ids_newest_first) <= min_remote_keep:
        return set(verified_ids_newest_first)

    keep: set[str] = set()
    # Keep N most recent.
    for bid in verified_ids_newest_first[:keep_recent]:
        keep.add(bid)

    # Keep one (newest) per UTC day for keep_daily distinct days.
    days_seen: set[str] = set()
    for bid in verified_ids_newest_first:
        day = bid[:10]  # YYYY-MM-DD
        if day not in days_seen:
            days_seen.add(day)
            keep.add(bid)
            if len(days_seen) >= keep_daily:
                break

    # Ensure minimum floor.
    for bid in verified_ids_newest_first:
        if len(keep) >= min_remote_keep:
            break
        keep.add(bid)
    return keep


class Uploader:
    """Processes pending outbox backups, verifies remote hashes, and writes receipts."""

    def __init__(
        self,
        cfg: AppConfig,
        *,
        rclone_runner: Callable[..., subprocess.CompletedProcess[str]] = run_rclone_cmd,
        remote_hasher: Callable[[Path, str], str] = stream_rclone_sha256,
        now_fn: Callable[[], float] = utc_now_ts,
    ) -> None:
        self.cfg = cfg
        self.rclone_runner = rclone_runner
        self.remote_hasher = remote_hasher
        self.now_fn = now_fn

    def _remote_dir(self, backup_id: str) -> str:
        base = self.cfg.upload.remote_base_path.strip("/")
        return f"{self.cfg.upload.remote_name}:{base}/{backup_id}"

    def _receipt_path(self, backup_id: str) -> Path:
        return self.cfg.paths.receipts_dir / f"{backup_id}.receipt.json"

    def process_once(self) -> dict[str, int]:
        outbox = self.cfg.paths.outbox_dir
        summary = {"uploaded": 0, "skipped": 0, "failed": 0, "pruned_local": 0}
        if not outbox.is_dir():
            return summary

        candidates = sorted(
            d for d in outbox.iterdir()
            if d.is_dir() and not d.name.startswith(".tmp-")
        )
        for backup_dir in candidates:
            manifest = read_json(backup_dir / "manifest.json")
            if not manifest:
                summary["skipped"] += 1
                continue

            backup_id = str(manifest.get("backup_id", backup_dir.name))
            receipt_file = self._receipt_path(backup_id)
            existing = read_json(receipt_file)

            if existing and existing.get("status") == "verified":
                summary["skipped"] += 1
                continue

            now = self.now_fn()
            if existing and existing.get("next_retry_ts", 0) > now:
                summary["skipped"] += 1
                continue

            attempts = int(existing.get("attempts", 0)) + 1 if existing else 1
            try:
                remote_path = self._upload_and_verify(backup_dir, manifest)
                receipt = {
                    "backup_id": backup_id,
                    "status": "verified",
                    "remote_path": remote_path,
                    "sha256": manifest["sha256"],
                    "archive_size": manifest["archive_size"],
                    "verified_at": utc_now_iso(),
                    "attempts": attempts,
                    "error": None,
                }
                write_atomic_json(receipt_file, receipt)
                summary["uploaded"] += 1
                log.info("Verified Drive backup: %s -> %s", backup_id, remote_path)
            except Exception as exc:
                delay = next_retry_delay(attempts, self.cfg.upload.retry_delays_sec)
                receipt = {
                    "backup_id": backup_id,
                    "status": "failed",
                    "remote_path": self._remote_dir(backup_id),
                    "attempts": attempts,
                    "next_retry_ts": now + delay,
                    "error": str(exc)[:300],
                    "updated_at": utc_now_iso(),
                }
                write_atomic_json(receipt_file, receipt)
                summary["failed"] += 1
                log.warning("Upload failed for %s (attempt %d, retry in %ds): %s", backup_id, attempts, delay, exc)

        summary["pruned_local"] = self._prune_old_local_verified()
        return summary

    def _upload_and_verify(self, backup_dir: Path, manifest: dict[str, Any]) -> str:
        backup_id = str(manifest["backup_id"])
        archive_name = str(manifest["archive_name"])
        expected_sha = str(manifest["sha256"])
        archive_path = backup_dir / archive_name
        manifest_path = backup_dir / "manifest.json"
        if not archive_path.is_file():
            raise FileNotFoundError(f"Missing local archive: {archive_name}")

        remote_dir = self._remote_dir(backup_id)
        remote_archive = f"{remote_dir}/{archive_name}"

        # 1. Copy archive and manifest to unique remote folder (never mirror deletions).
        for src in (archive_path, manifest_path):
            res = self.rclone_runner(
                self.cfg.paths.rclone_config,
                ["copyto", str(src), f"{remote_dir}/{src.name}"],
                rclone_bin=self.cfg.upload.rclone_bin,
            )
            if res.returncode != 0:
                raise RuntimeError(f"rclone copyto failed for {src.name}: {res.stderr.strip()}")

        # 2. Stream back remote archive through SHA-256 and compare with manifest.
        actual_sha = self.remote_hasher(
            self.cfg.paths.rclone_config,
            remote_archive,
            rclone_bin=self.cfg.upload.rclone_bin,
        )
        if actual_sha.lower() != expected_sha.lower():
            raise RuntimeError(
                f"Remote checksum mismatch for {backup_id}: expected {expected_sha}, got {actual_sha}"
            )

        # 3. Publish completion marker last.
        marker_tmp = backup_dir / f".COMPLETE-{os.getpid()}.json"
        try:
            marker_tmp.write_text(
                json.dumps(
                    {
                        "backup_id": backup_id,
                        "sha256": expected_sha,
                        "verified_at": utc_now_iso(),
                    },
                    indent=2,
                ) + "\n",
                encoding="utf-8",
            )
            res = self.rclone_runner(
                self.cfg.paths.rclone_config,
                ["copyto", str(marker_tmp), f"{remote_dir}/COMPLETE.json"],
                rclone_bin=self.cfg.upload.rclone_bin,
            )
            if res.returncode != 0:
                raise RuntimeError(f"rclone copyto COMPLETE.json failed: {res.stderr.strip()}")
        finally:
            marker_tmp.unlink(missing_ok=True)

        return remote_dir

    def _prune_old_local_verified(self) -> int:
        """Keep at least `keep_local_verified` verified local copies; never delete unverified."""
        outbox = self.cfg.paths.outbox_dir
        if not outbox.is_dir():
            return 0
        verified_dirs: list[tuple[str, Path]] = []
        for d in outbox.iterdir():
            if not d.is_dir() or d.name.startswith(".tmp-"):
                continue
            receipt = read_json(self._receipt_path(d.name))
            if receipt and receipt.get("status") == "verified":
                verified_dirs.append((receipt.get("verified_at", d.name), d))

        verified_dirs.sort(key=lambda item: item[0], reverse=True)
        keep_n = max(1, self.cfg.backup.keep_local_verified)
        pruned = 0
        for _, old_dir in verified_dirs[keep_n:]:
            # Note: uploader may only have read access to outbox in hardened setup;
            # ignore PermissionError cleanly (controller can prune if configured).
            try:
                shutil.rmtree(old_dir)
                pruned += 1
            except OSError:
                pass
        return pruned


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Upload pending UNO Q backups to Google Drive")
    parser.add_argument("--config", help="Path to config.toml", default=None)
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load_config(args.config)
    summary = Uploader(cfg).process_once()
    log.info("Upload run complete: %s", summary)
    return 0 if summary["failed"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
