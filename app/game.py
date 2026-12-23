"""Paper Minecraft child process manager with fixed arguments and log parsing."""

from __future__ import annotations

from collections import deque
from pathlib import Path
from typing import Callable
import logging
import re
import subprocess
import threading
import time

from app.config import GameConfig, PathsConfig

log = logging.getLogger(__name__)

# Matches Paper / vanilla readiness line: e.g. [12:00:00 INFO]: Done (4.321s)! For help, type "help"
READY_RE = re.compile(r'Done \([\d.]+s\)! For help, type "help"')
# Matches player join/leave
JOIN_RE = re.compile(r"\]: ([A-Za-z0-9_]{1,16}) joined the game")
LEAVE_RE = re.compile(r"\]: ([A-Za-z0-9_]{1,16}) left the game")
# Matches `list` command output: "There are X of a max of Y players online:"
LIST_RE = re.compile(r"There are (\d+) of a max of \d+ players online")


class GameProcess:
    """Manages a single Paper JVM child process safely (no shell, fixed args)."""

    def __init__(
        self,
        paths: PathsConfig,
        game: GameConfig,
        *,
        on_unexpected_exit: Callable[[int], None] | None = None,
    ) -> None:
        self.paths = paths
        self.game = game
        self.on_unexpected_exit = on_unexpected_exit

        self._lock = threading.RLock()
        self._proc: subprocess.Popen[str] | None = None
        self._reader_thread: threading.Thread | None = None
        self._state: str = "stopped"  # stopped | starting | running | stopping | crashed
        self._ready: bool = False
        self._players_known: bool = False
        self._online_players: set[str] = set()
        self._player_count: int | None = None
        self._last_non_empty_ts: float = time.monotonic()
        self._stopping_intentionally: bool = False
        self._recent_logs: deque[str] = deque(maxlen=100)
        self._last_exit_code: int | None = None

    def build_command(self) -> list[str]:
        """Fixed, non-shell Java launch command with tuned low-RAM G1GC flags."""
        jar_path = (self.paths.server_dir / self.game.paper_jar).resolve()
        return [
            self.game.java_bin,
            f"-Xms{self.game.xms_mb}M",
            f"-Xmx{self.game.xmx_mb}M",
            "-XX:+UseG1GC",
            "-XX:+ParallelRefProcEnabled",
            "-XX:MaxGCPauseMillis=200",
            "-XX:+UnlockExperimentalVMOptions",
            "-XX:+DisableExplicitGC",
            "-XX:G1NewSizePercent=30",
            "-XX:G1MaxNewSizePercent=40",
            "-XX:G1HeapRegionSize=8M",
            "-XX:G1ReservePercent=20",
            "-XX:G1HeapWastePercent=5",
            "-XX:G1MixedGCCountTarget=4",
            "-XX:InitiatingHeapOccupancyPercent=15",
            "-XX:G1MixedGCLiveThresholdPercent=90",
            "-XX:G1RSetUpdatingPauseTimePercent=5",
            "-XX:SurvivorRatio=32",
            "-XX:+PerfDisableSharedMem",
            "-XX:MaxTenuringThreshold=1",
            "-jar",
            str(jar_path),
            "--nogui",
        ]

    def validate_start_prerequisites(self) -> str | None:
        """Return an error reason string if Paper cannot safely start, else None."""
        if self.paths.restore_marker.exists():
            return "Restore marker present; finish or clear manual restore before starting"

        jar_path = self.paths.server_dir / self.game.paper_jar
        if not jar_path.is_file():
            return f"Missing Paper JAR: {jar_path.name}"

        eula_path = self.paths.server_dir / "eula.txt"
        if not eula_path.is_file() or "eula=true" not in eula_path.read_text(encoding="utf-8", errors="ignore").lower():
            return "Minecraft EULA not accepted in eula.txt"

        # Never generate a replacement world if an existing save directory is missing level.dat
        # or if we have previously seen a world marker.
        world_dir = self.paths.server_dir / self.game.world_name
        initialized_marker = self.paths.state_dir / "world.initialized"
        if initialized_marker.exists() and not (world_dir / "level.dat").is_file():
            return f"Existing world '{self.game.world_name}' is missing level.dat; refusing to generate a replacement world"

        return None

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    @property
    def is_alive(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    @property
    def player_count(self) -> int | None:
        """Return known player count, or None if unknown (treated as busy)."""
        with self._lock:
            if self._state != "running" or not self._players_known:
                return None
            return self._player_count

    @property
    def empty_for_sec(self) -> float | None:
        """Seconds the running server has continuously had 0 confirmed players."""
        with self._lock:
            if self._state != "running" or not self._players_known or self._player_count != 0:
                return None
            return max(0.0, time.monotonic() - self._last_non_empty_ts)

    @property
    def last_exit_code(self) -> int | None:
        with self._lock:
            return self._last_exit_code

    def recent_logs(self, lines: int = 30) -> list[str]:
        with self._lock:
            return list(self._recent_logs)[-lines:]

    def start(self) -> None:
        """Start the Paper JVM process. Raises RuntimeError if already running or invalid."""
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                raise RuntimeError("Game process is already running")

            err = self.validate_start_prerequisites()
            if err:
                raise RuntimeError(err)

            cmd = self.build_command()
            log.info("Starting Paper: %s", " ".join(cmd))
            self._stopping_intentionally = False
            self._ready = False
            self._players_known = False
            self._online_players.clear()
            self._player_count = None
            self._last_non_empty_ts = time.monotonic()
            self._state = "starting"

            self._proc = subprocess.Popen(
                cmd,
                cwd=str(self.paths.server_dir),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                shell=False,
            )
            self._reader_thread = threading.Thread(
                target=self._drain_output,
                args=(self._proc,),
                name="paper-stdout-reader",
                daemon=True,
            )
            self._reader_thread.start()

    def send_command(self, command: str) -> bool:
        """Send a safe, fixed server console command via Java stdin."""
        with self._lock:
            proc = self._proc
            if proc is None or proc.poll() is not None or proc.stdin is None:
                return False
            try:
                proc.stdin.write(command.strip() + "\n")
                proc.stdin.flush()
                return True
            except OSError:
                return False

    def broadcast_countdown(self, seconds: int, reason: str = "Scheduled maintenance backup") -> None:
        """Send a brief in-game countdown before a confirmed maintenance stop."""
        if seconds <= 0:
            return
        steps = [s for s in (30, 15, 10, 5, 3, 2, 1) if s <= seconds]
        if seconds not in steps:
            steps.insert(0, seconds)
        steps = sorted(set(steps), reverse=True)
        prev = seconds
        for step in steps:
            wait = prev - step
            if wait > 0:
                time.sleep(wait)
            self.send_command(f"say Server stopping in {step}s for {reason}.")
            prev = step
        if prev > 0:
            time.sleep(prev)

    def stop_gracefully(self, timeout_sec: int | None = None) -> bool:
        """Send `stop` via stdin, drain output, and wait for clean exit.

        Returns True iff the process exited cleanly (exit code 0 or already stopped).
        Never force-kills as a clean exit.
        """
        timeout = self.game.stop_timeout_sec if timeout_sec is None else timeout_sec
        with self._lock:
            proc = self._proc
            if proc is None or proc.poll() is not None:
                self._state = "stopped"
                self._players_known = False
                self._player_count = None
                return True
            self._stopping_intentionally = True
            self._state = "stopping"

        self.send_command("stop")
        try:
            exit_code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            log.error("Paper did not exit within %ss after 'stop' command", timeout)
            with self._lock:
                self._state = "running" if proc.poll() is None else "stopped"
            return False

        if self._reader_thread is not None:
            self._reader_thread.join(timeout=5)

        with self._lock:
            self._last_exit_code = exit_code
            self._proc = None
            self._state = "stopped"
            self._ready = False
            self._players_known = False
            self._online_players.clear()
            self._player_count = None

        return exit_code == 0

    def _drain_output(self, proc: subprocess.Popen[str]) -> None:
        assert proc.stdout is not None
        try:
            for raw_line in proc.stdout:
                line = raw_line.rstrip("\r\n")
                self._parse_log_line(line)
        except Exception:
            log.exception("Error reading Paper stdout")
        finally:
            exit_code = proc.wait()
            notify = False
            with self._lock:
                if self._proc is proc:
                    self._last_exit_code = exit_code
                    self._proc = None
                    self._ready = False
                    self._players_known = False
                    self._online_players.clear()
                    self._player_count = None
                    if self._stopping_intentionally:
                        self._state = "stopped"
                    else:
                        self._state = "crashed"
                        notify = True
            if notify and self.on_unexpected_exit is not None:
                try:
                    self.on_unexpected_exit(exit_code)
                except Exception:
                    log.exception("on_unexpected_exit callback failed")

    def _parse_log_line(self, line: str) -> None:
        with self._lock:
            self._recent_logs.append(line)
            if READY_RE.search(line):
                self._ready = True
                self._state = "running"
                self._players_known = True
                self._player_count = len(self._online_players)
                self._last_non_empty_ts = time.monotonic()
                # Persist marker once a world exists so missing world is caught later.
                world_dat = self.paths.server_dir / self.game.world_name / "level.dat"
                if world_dat.is_file():
                    try:
                        self.paths.state_dir.mkdir(parents=True, exist_ok=True)
                        (self.paths.state_dir / "world.initialized").write_text("ok\n", encoding="utf-8")
                    except OSError:
                        pass
                return

            m_join = JOIN_RE.search(line)
            if m_join:
                self._online_players.add(m_join.group(1))
                self._players_known = True
                self._player_count = len(self._online_players)
                self._last_non_empty_ts = time.monotonic()
                return

            m_leave = LEAVE_RE.search(line)
            if m_leave:
                self._online_players.discard(m_leave.group(1))
                self._players_known = True
                self._player_count = len(self._online_players)
                if self._player_count == 0:
                    self._last_non_empty_ts = time.monotonic()
                return

            m_list = LIST_RE.search(line)
            if m_list:
                count = int(m_list.group(1))
                self._players_known = True
                self._player_count = count
                if count > 0:
                    self._last_non_empty_ts = time.monotonic()
