"""Tests for controller lifecycle, desired state, crash limits, and stale job recovery."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch
import tempfile
import unittest

from app.config import AppConfig, BackupConfig, GameConfig, HostConfig, PathsConfig, UploadConfig
from app.game import GameProcess
from app.jobs import ConflictError, HostController
from app.store import StateStore


def make_test_config(root: Path, *, max_restarts: int = 3) -> AppConfig:
    server_dir = root / "server"
    state_dir = root / "state"
    outbox_dir = root / "outbox"
    receipts_dir = root / "receipts"
    server_dir.mkdir(parents=True, exist_ok=True)
    state_dir.mkdir(parents=True, exist_ok=True)
    outbox_dir.mkdir(parents=True, exist_ok=True)
    receipts_dir.mkdir(parents=True, exist_ok=True)
    (server_dir / "paper.jar").write_bytes(b"fake-jar")
    (server_dir / "eula.txt").write_text("eula=true\n", encoding="utf-8")
    (server_dir / "server.properties").write_text("online-mode=true\n", encoding="utf-8")
    (server_dir / "world").mkdir(exist_ok=True)
    (server_dir / "world" / "level.dat").write_bytes(b"leveldata")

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
        game=GameConfig(
            max_restarts=max_restarts,
            restart_window_sec=600,
            min_free_ram_mb=0,
        ),
        backup=BackupConfig(
            enabled=True,
            min_free_bytes=1024,
        ),
        upload=UploadConfig(),
    )


class TestLifecycle(unittest.TestCase):
    def test_desired_state_and_stale_jobs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "test.db"
            store = StateStore(db)
            self.assertEqual(store.get_desired_state(), "stopped")
            store.set_desired_state("running")
            self.assertEqual(store.get_desired_state(), "running")

            job = store.create_job("start", "manual")
            self.assertEqual(job["status"], "queued")
            failed_count = store.mark_stale_jobs_failed()
            self.assertEqual(failed_count, 1)
            reloaded = store.get_job(job["id"])
            assert reloaded is not None
            self.assertEqual(reloaded["status"], "failed")
            self.assertIn("controller restart", reloaded["error"])
            store.close()

    def test_crash_rate_limit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = make_test_config(Path(td), max_restarts=3)
            ctrl = HostController(cfg)
            try:
                ctrl.store.set_desired_state("running")
                ctrl.store.record_restart("crash-1")
                ctrl.store.record_restart("crash-2")
                self.assertFalse(ctrl._crash_limit_reached())
                ctrl.store.record_restart("crash-3")
                self.assertTrue(ctrl._crash_limit_reached())
                ctrl._handle_unexpected_exit(1)
                self.assertIsNotNone(ctrl.store.get_hold_reason())
            finally:
                ctrl.shutdown()

    def test_prerequisites_block_restore_marker_and_missing_world(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = make_test_config(Path(td))
            gp = GameProcess(cfg.paths, cfg.game)
            self.assertIsNone(gp.validate_start_prerequisites())

            # Restore marker holds startup.
            cfg.paths.restore_marker.write_text("in progress\n", encoding="utf-8")
            err = gp.validate_start_prerequisites()
            self.assertIsNotNone(err)
            self.assertIn("Restore marker", err or "")
            cfg.paths.restore_marker.unlink()

            # Missing existing world holds startup instead of generating a new one.
            (cfg.paths.state_dir / "world.initialized").write_text("ok\n", encoding="utf-8")
            (cfg.paths.server_dir / "world" / "level.dat").unlink()
            err = gp.validate_start_prerequisites()
            self.assertIsNotNone(err)
            self.assertIn("missing level.dat", err or "")

    def test_duplicate_operation_rejected_with_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = make_test_config(Path(td))
            ctrl = HostController(cfg)
            try:
                # Hold lock manually to simulate active job.
                self.assertTrue(ctrl._op_lock.acquire(blocking=False))
                try:
                    with self.assertRaises(ConflictError):
                        ctrl.enqueue_start(reason="manual")
                finally:
                    ctrl._op_lock.release()
            finally:
                ctrl.shutdown()

    def test_shutdown_preserves_desired_running_state(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = make_test_config(Path(td))
            ctrl = HostController(cfg)
            ctrl.store.set_desired_state("running")
            ctrl.shutdown()

            reopened = StateStore(cfg.paths.db_path)
            self.assertEqual(reopened.get_desired_state(), "running")
            reopened.close()

    def test_log_parsing_readiness_and_players(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = make_test_config(Path(td))
            gp = GameProcess(cfg.paths, cfg.game)
            self.assertIsNone(gp.player_count)
            gp._parse_log_line('[12:00:01 INFO]: Done (3.210s)! For help, type "help"')
            self.assertEqual(gp.state, "running")
            self.assertEqual(gp.player_count, 0)
            gp._parse_log_line("[12:00:05 INFO]: Alex joined the game")
            self.assertEqual(gp.player_count, 1)
            gp._parse_log_line("[12:00:06 INFO]: Steve joined the game")
            self.assertEqual(gp.player_count, 2)
            gp._parse_log_line("[12:00:10 INFO]: Alex left the game")
            self.assertEqual(gp.player_count, 1)
            gp._parse_log_line("[12:00:15 INFO]: There are 0 of a max of 20 players online:")
            self.assertEqual(gp.player_count, 0)

    def test_backup_refuses_when_running_and_player_count_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = make_test_config(Path(td))
            ctrl = HostController(cfg)
            try:
                ctrl.game._state = "running"
                ctrl.game._players_known = False
                with self.assertRaises(ConflictError):
                    ctrl.enqueue_backup(confirm_maintenance_stop=False)
            finally:
                ctrl.shutdown()

    def test_fixed_java_command_has_no_shell_interpolation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = make_test_config(Path(td))
            gp = GameProcess(cfg.paths, cfg.game)
            cmd = gp.build_command()
            self.assertIn("-Xms512M", cmd)
            self.assertIn("-Xmx2048M", cmd)
            self.assertIn("--nogui", cmd)
            self.assertEqual(cmd[-3], "-jar")


if __name__ == "__main__":
    unittest.main()
