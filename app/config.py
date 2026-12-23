"""Configuration loader for UNO Q Minecraft host (stdlib tomllib, no secrets)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import os
import tomllib


@dataclass(frozen=True)
class HostConfig:
    bind_host: str = "127.0.0.1"
    bind_port: int = 8080
    admin_token_file: Path = Path("/var/lib/uno-host/state/admin.token")
    allowed_origins: tuple[str, ...] = (
        "http://127.0.0.1:8080",
        "http://localhost:8080",
    )


@dataclass(frozen=True)
class PathsConfig:
    server_dir: Path = Path("/var/lib/uno-host/server")
    state_dir: Path = Path("/var/lib/uno-host/state")
    outbox_dir: Path = Path("/var/lib/uno-host/outbox")
    receipts_dir: Path = Path("/var/lib/uno-host/receipts")
    restore_marker: Path = Path("/var/lib/uno-host/state/restore.in-progress")
    rclone_config: Path = Path("/var/lib/uno-upload/rclone.conf")

    @property
    def db_path(self) -> Path:
        return self.state_dir / "uno-host.db"


@dataclass(frozen=True)
class GameConfig:
    java_bin: str = "/usr/bin/java"
    paper_jar: str = "paper.jar"
    paper_build: str = "unpinned"
    world_name: str = "world"
    xms_mb: int = 512
    xmx_mb: int = 2048
    min_free_ram_mb: int = 256
    stop_timeout_sec: int = 90
    max_restarts: int = 3
    restart_window_sec: int = 600


@dataclass(frozen=True)
class BackupConfig:
    enabled: bool = True
    interval_sec: int = 7200
    empty_grace_sec: int = 300
    overdue_sec: int = 14400
    min_free_bytes: int = 1024 * 1024 * 1024  # 1 GiB
    keep_local_verified: int = 1
    maintenance_countdown_sec: int = 15


@dataclass(frozen=True)
class UploadConfig:
    rclone_bin: str = "rclone"
    remote_name: str = "gdrive"
    remote_base_path: str = "Minecraft/uno-q"
    keep_recent: int = 6
    keep_daily: int = 7
    min_remote_keep: int = 2
    retry_delays_sec: tuple[int, ...] = (300, 900, 1800, 3600)


@dataclass(frozen=True)
class AppConfig:
    host: HostConfig = field(default_factory=HostConfig)
    paths: PathsConfig = field(default_factory=PathsConfig)
    game: GameConfig = field(default_factory=GameConfig)
    backup: BackupConfig = field(default_factory=BackupConfig)
    upload: UploadConfig = field(default_factory=UploadConfig)


def load_config(path: str | Path | None = None) -> AppConfig:
    """Load TOML config from explicit path, UNO_HOST_CONFIG env, or defaults."""
    raw_path = path or os.environ.get("UNO_HOST_CONFIG")
    if not raw_path:
        default_path = Path("/etc/uno-host/config.toml")
        if not default_path.exists():
            return AppConfig()
        raw_path = default_path

    cfg_path = Path(raw_path)
    with cfg_path.open("rb") as f:
        data = tomllib.load(f)

    h = data.get("host", {})
    p = data.get("paths", {})
    g = data.get("game", {})
    b = data.get("backup", {})
    u = data.get("upload", {})

    return AppConfig(
        host=HostConfig(
            bind_host=str(h.get("bind_host", "127.0.0.1")),
            bind_port=int(h.get("bind_port", 8080)),
            admin_token_file=Path(h.get("admin_token_file", "/var/lib/uno-host/state/admin.token")),
            allowed_origins=tuple(h.get("allowed_origins", ("http://127.0.0.1:8080", "http://localhost:8080"))),
        ),
        paths=PathsConfig(
            server_dir=Path(p.get("server_dir", "/var/lib/uno-host/server")),
            state_dir=Path(p.get("state_dir", "/var/lib/uno-host/state")),
            outbox_dir=Path(p.get("outbox_dir", "/var/lib/uno-host/outbox")),
            receipts_dir=Path(p.get("receipts_dir", "/var/lib/uno-host/receipts")),
            restore_marker=Path(p.get("restore_marker", "/var/lib/uno-host/state/restore.in-progress")),
            rclone_config=Path(p.get("rclone_config", "/var/lib/uno-upload/rclone.conf")),
        ),
        game=GameConfig(
            java_bin=str(g.get("java_bin", "/usr/bin/java")),
            paper_jar=str(g.get("paper_jar", "paper.jar")),
            paper_build=str(g.get("paper_build", "unpinned")),
            world_name=str(g.get("world_name", "world")),
            xms_mb=int(g.get("xms_mb", 512)),
            xmx_mb=int(g.get("xmx_mb", 2048)),
            min_free_ram_mb=int(g.get("min_free_ram_mb", 256)),
            stop_timeout_sec=int(g.get("stop_timeout_sec", 90)),
            max_restarts=int(g.get("max_restarts", 3)),
            restart_window_sec=int(g.get("restart_window_sec", 600)),
        ),
        backup=BackupConfig(
            enabled=bool(b.get("enabled", True)),
            interval_sec=int(b.get("interval_sec", 7200)),
            empty_grace_sec=int(b.get("empty_grace_sec", 300)),
            overdue_sec=int(b.get("overdue_sec", 14400)),
            min_free_bytes=int(b.get("min_free_bytes", 1024 * 1024 * 1024)),
            keep_local_verified=int(b.get("keep_local_verified", 1)),
            maintenance_countdown_sec=int(b.get("maintenance_countdown_sec", 15)),
        ),
        upload=UploadConfig(
            rclone_bin=str(u.get("rclone_bin", "rclone")),
            remote_name=str(u.get("remote_name", "gdrive")),
            remote_base_path=str(u.get("remote_base_path", "Minecraft/uno-q")),
            keep_recent=int(u.get("keep_recent", 6)),
            keep_daily=int(u.get("keep_daily", 7)),
            min_remote_keep=int(u.get("min_remote_keep", 2)),
            retry_delays_sec=tuple(int(x) for x in u.get("retry_delays_sec", (300, 900, 1800, 3600))),
        ),
    )
