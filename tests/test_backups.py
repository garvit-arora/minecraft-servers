"""Tests for snapshot creation, exclusions, disk full, upload retries, corruption, and restore."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import json
import tarfile
import tempfile
import unittest

from app.config import AppConfig, BackupConfig, GameConfig, HostConfig, PathsConfig, UploadConfig
from app.restore import RestoreError, safe_extract_archive, stage_and_swap, verify_manifest_and_hash
from app.snapshot import SnapshotError, create_snapshot, recover_interrupted_work
from app.upload import Uploader, read_json, select_backups_to_keep


def make_backup_env(root: Path) -> AppConfig:
    server_dir = root / "server"
    state_dir = root / "state"
    outbox_dir = root / "outbox"
    receipts_dir = root / "receipts"
    server_dir.mkdir(parents=True, exist_ok=True)
    state_dir.mkdir(parents=True, exist_ok=True)
    outbox_dir.mkdir(parents=True, exist_ok=True)
    receipts_dir.mkdir(parents=True, exist_ok=True)

    (server_dir / "world").mkdir()
    (server_dir / "world" / "level.dat").write_bytes(b"real-world-data-12345")
    (server_dir / "server.properties").write_text("online-mode=true\nview-distance=5\n", encoding="utf-8")
    (server_dir / "whitelist.json").write_text("[]\n", encoding="utf-8")
    # Files that must be excluded
    (server_dir / "paper.jar").write_bytes(b"binary-jar-excluded")
    (server_dir / "logs").mkdir()
    (server_dir / "logs" / "latest.log").write_text("log line\n", encoding="utf-8")
    (server_dir / ".env").write_text("SECRET=nope\n", encoding="utf-8")

    return AppConfig(
        host=HostConfig(admin_token_file=state_dir / "admin.token"),
        paths=PathsConfig(
            server_dir=server_dir,
            state_dir=state_dir,
            outbox_dir=outbox_dir,
            receipts_dir=receipts_dir,
            restore_marker=state_dir / "restore.in-progress",
            rclone_config=root / "rclone.conf",
        ),
        game=GameConfig(paper_build="1.21.4-test", world_name="world"),
        backup=BackupConfig(enabled=True, min_free_bytes=1024, keep_local_verified=1),
        upload=UploadConfig(retry_delays_sec=(300, 900, 1800, 3600)),
    )


class TestBackups(unittest.TestCase):
    def test_snapshot_excludes_secrets_logs_and_jars(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = make_backup_env(Path(td))
            manifest = create_snapshot(cfg.paths, cfg.game, cfg.backup, reason="test", backup_id="2026-12-23T120000Z")
            archive = cfg.paths.outbox_dir / manifest["backup_id"] / manifest["archive_name"]
            self.assertTrue(archive.is_file())

            with tarfile.open(archive, "r:gz") as tf:
                names = set(tf.getnames())
            self.assertIn("world/level.dat", names)
            self.assertIn("server.properties", names)
            self.assertIn("whitelist.json", names)
            self.assertNotIn("paper.jar", names)
            self.assertNotIn("logs/latest.log", names)
            self.assertNotIn(".env", names)

    def test_snapshot_fails_when_disk_full(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = make_backup_env(Path(td))
            huge_min = 10**18  # 1 exabyte
            low_cfg = BackupConfig(min_free_bytes=huge_min)
            with self.assertRaises(SnapshotError):
                create_snapshot(cfg.paths, cfg.game, low_cfg, reason="disk-full-test")

    def test_recover_interrupted_tmp_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            outbox = Path(td) / "outbox"
            stale = outbox / ".tmp-2026-12-23T000000Z"
            stale.mkdir(parents=True)
            (stale / "partial.tar.gz").write_bytes(b"half")
            removed = recover_interrupted_work(outbox)
            self.assertEqual(removed, 1)
            self.assertFalse(stale.exists())

    def test_uploader_retries_on_lost_wifi_and_verifies_on_success(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = make_backup_env(Path(td))
            manifest = create_snapshot(cfg.paths, cfg.game, cfg.backup, backup_id="2026-12-23T120000Z")
            now = [1000.0]

            # Attempt 1: Wi-Fi down (rclone fails)
            def fail_rclone(conf: Path, args: list[str], **kwargs: object) -> SimpleNamespace:
                return SimpleNamespace(returncode=1, stdout="", stderr="network unreachable")

            up_fail = Uploader(cfg, rclone_runner=fail_rclone, now_fn=lambda: now[0])
            s1 = up_fail.process_once()
            self.assertEqual(s1["failed"], 1)
            receipt = read_json(cfg.paths.receipts_dir / f"{manifest['backup_id']}.receipt.json")
            assert receipt is not None
            self.assertEqual(receipt["status"], "failed")
            self.assertEqual(receipt["attempts"], 1)
            self.assertEqual(receipt["next_retry_ts"], 1300.0)

            # Before retry time, uploader skips.
            now[0] = 1100.0
            s_skip = up_fail.process_once()
            self.assertEqual(s_skip["skipped"], 1)

            # After retry time, upload succeeds with matching SHA-256.
            now[0] = 1400.0

            def ok_rclone(conf: Path, args: list[str], **kwargs: object) -> SimpleNamespace:
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            up_ok = Uploader(
                cfg,
                rclone_runner=ok_rclone,
                remote_hasher=lambda conf, remote, **kw: manifest["sha256"],
                now_fn=lambda: now[0],
            )
            s2 = up_ok.process_once()
            self.assertEqual(s2["uploaded"], 1)
            receipt2 = read_json(cfg.paths.receipts_dir / f"{manifest['backup_id']}.receipt.json")
            assert receipt2 is not None
            self.assertEqual(receipt2["status"], "verified")

    def test_uploader_rejects_corrupt_remote_checksum(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = make_backup_env(Path(td))
            manifest = create_snapshot(cfg.paths, cfg.game, cfg.backup, backup_id="2026-12-23T120000Z")

            def ok_rclone(conf: Path, args: list[str], **kwargs: object) -> SimpleNamespace:
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            up = Uploader(
                cfg,
                rclone_runner=ok_rclone,
                remote_hasher=lambda conf, remote, **kw: "0" * 64,
            )
            summary = up.process_once()
            self.assertEqual(summary["failed"], 1)
            receipt = read_json(cfg.paths.receipts_dir / f"{manifest['backup_id']}.receipt.json")
            assert receipt is not None
            self.assertIn("checksum mismatch", receipt["error"].lower())

    def test_restore_blocks_bad_checksum_and_path_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = make_backup_env(root)
            manifest = create_snapshot(cfg.paths, cfg.game, cfg.backup, backup_id="2026-12-23T120000Z")
            bdir = cfg.paths.outbox_dir / manifest["backup_id"]
            archive = bdir / manifest["archive_name"]
            manifest_path = bdir / "manifest.json"

            # Tamper manifest hash
            bad_manifest = root / "bad_manifest.json"
            bad = dict(manifest)
            bad["sha256"] = "f" * 64
            bad_manifest.write_text(json.dumps(bad), encoding="utf-8")
            with self.assertRaises(RestoreError):
                verify_manifest_and_hash(archive, bad_manifest)

            # Craft archive with path traversal
            evil_tar = root / "evil.tar.gz"
            payload = root / "payload.txt"
            payload.write_text("evil", encoding="utf-8")
            with tarfile.open(evil_tar, "w:gz") as tf:
                tf.add(payload, arcname="../escape.txt")
            with self.assertRaises(RestoreError):
                safe_extract_archive(evil_tar, root / "extract")

            # Valid swap preserves rollback copy and paper.jar
            rollback = stage_and_swap(
                archive,
                manifest_path,
                cfg.paths.server_dir,
                restore_marker=cfg.paths.restore_marker,
            )
            self.assertTrue(rollback.is_dir())
            self.assertTrue((cfg.paths.server_dir / "world" / "level.dat").is_file())
            self.assertTrue((cfg.paths.server_dir / "paper.jar").is_file())
            self.assertFalse(cfg.paths.restore_marker.exists())

    def test_retention_keeps_recent_and_daily_with_floor(self) -> None:
        ids = [
            "2026-12-23T180000Z",
            "2026-12-23T160000Z",
            "2026-12-23T140000Z",
            "2026-12-23T120000Z",
            "2026-12-22T180000Z",
            "2026-12-21T180000Z",
            "2026-12-20T180000Z",
            "2026-12-19T180000Z",
        ]
        keep = select_backups_to_keep(ids, keep_recent=2, keep_daily=3, min_remote_keep=2)
        self.assertIn("2026-12-23T180000Z", keep)
        self.assertIn("2026-12-23T160000Z", keep)
        self.assertIn("2026-12-22T180000Z", keep)
        self.assertIn("2026-12-21T180000Z", keep)
        self.assertNotIn("2026-12-19T180000Z", keep)


if __name__ == "__main__":
    unittest.main()
