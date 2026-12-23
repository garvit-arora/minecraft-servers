"""Serialized lifecycle job runner (single lock), crash guard, and backup scheduler."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
import json
import logging
import threading
import time

from app.config import AppConfig
from app.game import GameProcess
from app.metrics import collect_metrics, parse_iso_age_sec, read_memory_mb
from app.snapshot import SnapshotError, create_snapshot, recover_interrupted_work
from app.store import StateStore

log = logging.getLogger(__name__)


class ConflictError(RuntimeError):
    """Raised when another lifecycle operation is already queued or running."""


class HostController:
    """Coordinates GameProcess, StateStore, snapshots, receipts, and auto-recovery."""

    def __init__(self, cfg: AppConfig) -> None:
        self.cfg = cfg
        self.cfg.paths.state_dir.mkdir(parents=True, exist_ok=True)
        self.cfg.paths.outbox_dir.mkdir(parents=True, exist_ok=True)
        self.cfg.paths.receipts_dir.mkdir(parents=True, exist_ok=True)

        self.store = StateStore(self.cfg.paths.db_path)
        self.game = GameProcess(
            self.cfg.paths,
            self.cfg.game,
            on_unexpected_exit=self._handle_unexpected_exit,
        )
        self._op_lock = threading.Lock()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="uno-job")
        self._shutdown_event = threading.Event()
        self._bg_thread: threading.Thread | None = None
        self._active_job_id: str | None = None

    def startup(self) -> None:
        """Reconcile stale jobs/staging dirs and resume if desired_state == 'running'."""
        stale_jobs = self.store.mark_stale_jobs_failed()
        stale_tmp = recover_interrupted_work(self.cfg.paths.outbox_dir)
        if stale_jobs or stale_tmp:
            log.info("Startup reconciliation: failed %d stale jobs, removed %d tmp dirs", stale_jobs, stale_tmp)

        self.ingest_receipts()

        if self.store.get_desired_state() == "running":
            err = self.game.validate_start_prerequisites()
            if err:
                log.warning("Holding auto-start: %s", err)
                self.store.set_hold_reason(err)
            elif self._crash_limit_reached():
                reason = (
                    f"Too many restarts (>= {self.cfg.game.max_restarts} "
                    f"in {self.cfg.game.restart_window_sec}s); holding startup"
                )
                log.warning(reason)
                self.store.set_hold_reason(reason)
            else:
                try:
                    self.enqueue_start(reason="boot-resume")
                except ConflictError:
                    pass

        self._bg_thread = threading.Thread(target=self._background_loop, name="uno-bg", daemon=True)
        self._bg_thread.start()

    def shutdown(self) -> None:
        """Clean OS shutdown: stop Java gracefully while preserving desired_state."""
        log.info("Controller shutdown: preserving desired_state=%s", self.store.get_desired_state())
        self._shutdown_event.set()
        if self._bg_thread is not None:
            self._bg_thread.join(timeout=3)
        if self.game.is_alive:
            self.game.stop_gracefully()
        self._executor.shutdown(wait=True, cancel_futures=False)
        self.store.close()

    def _crash_limit_reached(self) -> bool:
        count = self.store.count_recent_restarts(self.cfg.game.restart_window_sec)
        return count >= self.cfg.game.max_restarts

    def _handle_unexpected_exit(self, exit_code: int) -> None:
        log.error("Paper exited unexpectedly with code %s", exit_code)
        if self._shutdown_event.is_set():
            return
        if self.store.get_desired_state() != "running":
            return
        self.store.record_restart(f"crash-exit-{exit_code}")
        if self._crash_limit_reached():
            reason = (
                f"Paper crashed repeatedly (>= {self.cfg.game.max_restarts} times "
                f"in {self.cfg.game.restart_window_sec}s); auto-restart paused"
            )
            log.error(reason)
            self.store.set_hold_reason(reason)
            return
        try:
            self.enqueue_start(reason=f"auto-restart-after-exit-{exit_code}")
        except ConflictError:
            pass

    def _background_loop(self) -> None:
        while not self._shutdown_event.wait(timeout=30):
            try:
                self.ingest_receipts()
                self._maybe_schedule_backup()
            except Exception:
                log.exception("Background loop error")

    def ingest_receipts(self) -> int:
        """Ingest atomic upload receipt JSON files written by `uno-upload`."""
        rdir = self.cfg.paths.receipts_dir
        if not rdir.is_dir():
            return 0
        applied = 0
        for path in sorted(rdir.glob("*.receipt.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if self.store.apply_upload_receipt(data):
                    applied += 1
            except (OSError, json.JSONDecodeError):
                log.warning("Could not parse receipt file: %s", path.name)
        return applied

    def _maybe_schedule_backup(self) -> None:
        if not self.cfg.backup.enabled:
            return
        if self.game.state != "running":
            return
        if self._op_lock.locked():
            return
        # Unknown player count is treated as busy (empty_for_sec returns None).
        empty_for = self.game.empty_for_sec
        if empty_for is None or empty_for < self.cfg.backup.empty_grace_sec:
            return

        last_local = self.store.get_last_local_backup()
        if last_local is not None:
            age = parse_iso_age_sec(last_local["created_at"])
            if age is not None and age < self.cfg.backup.interval_sec:
                return

        try:
            self.enqueue_backup(confirm_maintenance_stop=False, reason="scheduled")
        except ConflictError:
            pass

    def _submit_job(self, kind: str, detail: str, fn: Any) -> dict[str, Any]:
        if not self._op_lock.acquire(blocking=False):
            raise ConflictError("Another server operation is already in progress")
        job = self.store.create_job(kind, detail=detail)
        self._active_job_id = job["id"]

        def _runner() -> None:
            self.store.update_job(job["id"], status="running")
            try:
                result = fn()
                self.store.update_job(job["id"], status="succeeded", result=result)
            except Exception as exc:
                log.exception("Job %s (%s) failed", job["id"], kind)
                self.store.update_job(job["id"], status="failed", error=str(exc))
            finally:
                self._active_job_id = None
                self._op_lock.release()

        self._executor.submit(_runner)
        return job

    def enqueue_start(self, *, reason: str = "manual") -> dict[str, Any]:
        err = self.game.validate_start_prerequisites()
        if err:
            self.store.set_hold_reason(err)
            raise ValueError(err)

        mem = read_memory_mb()
        if mem["available_mb"] is not None and mem["available_mb"] < self.cfg.game.min_free_ram_mb:
            raise ValueError(
                f"Low available RAM ({mem['available_mb']} MiB < {self.cfg.game.min_free_ram_mb} MiB)"
            )

        def _do_start() -> dict[str, Any]:
            if reason == "manual":
                self.store.clear_restart_events()
            self.store.set_hold_reason(None)
            self.store.set_desired_state("running")
            if self.game.is_alive:
                return {"state": self.game.state, "note": "already running"}
            self.game.start()
            return {"state": self.game.state, "reason": reason}

        return self._submit_job("start", reason, _do_start)

    def enqueue_stop(self, *, snapshot_on_exit: bool = True) -> dict[str, Any]:
        def _do_stop() -> dict[str, Any]:
            self.store.set_desired_state("stopped")
            self.store.set_hold_reason(None)
            clean = self.game.stop_gracefully()
            result: dict[str, Any] = {"clean_exit": clean}
            if clean and snapshot_on_exit and self.cfg.backup.enabled:
                try:
                    manifest = create_snapshot(
                        self.cfg.paths, self.cfg.game, self.cfg.backup, reason="clean-stop"
                    )
                    self.store.record_backup(
                        backup_id=manifest["backup_id"],
                        created_at=manifest["created_at"],
                        reason=manifest["reason"],
                        paper_build=manifest["paper_build"],
                        world_name=manifest["world_name"],
                        archive_name=manifest["archive_name"],
                        archive_size=manifest["archive_size"],
                        sha256=manifest["sha256"],
                    )
                    result["backup_id"] = manifest["backup_id"]
                except SnapshotError as exc:
                    result["backup_error"] = str(exc)
            return result

        return self._submit_job("stop", "manual-stop", _do_stop)

    def enqueue_restart(self) -> dict[str, Any]:
        def _do_restart() -> dict[str, Any]:
            self.store.set_hold_reason(None)
            self.store.set_desired_state("running")
            clean = self.game.stop_gracefully()
            if not clean:
                raise RuntimeError("Paper did not exit cleanly; aborting restart")
            self.game.start()
            return {"state": self.game.state, "clean_stop": True}

        return self._submit_job("restart", "manual-restart", _do_restart)

    def enqueue_backup(
        self,
        *,
        confirm_maintenance_stop: bool = False,
        reason: str = "manual",
    ) -> dict[str, Any]:
        # Check player count up front when running.
        if self.game.state == "running":
            pcount = self.game.player_count
            if (pcount is None or pcount > 0) and not confirm_maintenance_stop:
                raise ConflictError(
                    "Server is busy or player count is unknown; confirm maintenance stop to proceed"
                )

        def _do_backup() -> dict[str, Any]:
            was_running = self.game.is_alive or self.store.get_desired_state() == "running"
            need_restart = False
            manifest: dict[str, Any] | None = None
            backup_error: str | None = None

            if self.game.is_alive:
                pcount = self.game.player_count
                if (pcount is None or pcount > 0) and confirm_maintenance_stop:
                    self.game.broadcast_countdown(
                        self.cfg.backup.maintenance_countdown_sec,
                        reason="maintenance backup",
                    )
                clean = self.game.stop_gracefully()
                if not clean:
                    raise RuntimeError("Paper did not stop cleanly; preserving last good backup")
                need_restart = was_running

            try:
                manifest = create_snapshot(
                    self.cfg.paths, self.cfg.game, self.cfg.backup, reason=reason
                )
                self.store.record_backup(
                    backup_id=manifest["backup_id"],
                    created_at=manifest["created_at"],
                    reason=manifest["reason"],
                    paper_build=manifest["paper_build"],
                    world_name=manifest["world_name"],
                    archive_name=manifest["archive_name"],
                    archive_size=manifest["archive_size"],
                    sha256=manifest["sha256"],
                )
            except Exception as exc:
                backup_error = str(exc)
            finally:
                # Resume Paper immediately if it was meant to run, even if packaging failed.
                if need_restart and self.store.get_desired_state() == "running":
                    err = self.game.validate_start_prerequisites()
                    if err is None:
                        try:
                            self.game.start()
                        except Exception as start_exc:
                            log.exception("Failed to resume Paper after backup: %s", start_exc)
                            self.store.set_hold_reason(f"Post-backup restart failed: {start_exc}")
                    else:
                        self.store.set_hold_reason(err)

            if backup_error:
                raise RuntimeError(backup_error)
            assert manifest is not None
            return {
                "backup_id": manifest["backup_id"],
                "archive_size": manifest["archive_size"],
                "sha256": manifest["sha256"],
                "resumed": self.game.is_alive,
            }

        return self._submit_job("backup", reason, _do_backup)

    def get_status(self) -> dict[str, Any]:
        self.ingest_receipts()
        last_verified = self.store.get_last_verified_backup()
        last_local = self.store.get_last_local_backup()
        metrics = collect_metrics(
            self.cfg.paths.server_dir,
            last_verified_backup=last_verified,
            last_local_backup=last_local,
            overdue_sec=self.cfg.backup.overdue_sec,
            player_count=self.game.player_count,
        )
        return {
            "desired_state": self.store.get_desired_state(),
            "actual_state": self.game.state,
            "hold_reason": self.store.get_hold_reason(),
            "active_job_id": self._active_job_id,
            "paper_build": self.cfg.game.paper_build,
            "world_name": self.cfg.game.world_name,
            "metrics": metrics,
            "last_verified_backup": last_verified,
            "last_local_backup": last_local,
            "recent_logs": self.game.recent_logs(25),
        }
