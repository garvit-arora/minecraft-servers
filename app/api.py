"""FastAPI routes, admin token authentication, and same-origin protection."""

from __future__ import annotations

from pathlib import Path
from typing import Any
import hmac
import secrets

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from fastapi.responses import FileResponse
from pydantic import BaseModel

from app.config import AppConfig
from app.jobs import ConflictError, HostController
from app.mc_config import (
    add_whitelist_entry,
    get_editable_settings,
    read_whitelist,
    remove_whitelist_entry,
    update_server_properties,
    validate_username,
)


class BackupRequest(BaseModel):
    confirm_maintenance_stop: bool = False


class WhitelistRequest(BaseModel):
    username: str


class SettingsUpdateRequest(BaseModel):
    settings: dict[str, Any]


class ConsoleActionRequest(BaseModel):
    action: str


class ConsoleCommandRequest(BaseModel):
    command: str


SAFE_CONSOLE_ACTIONS: dict[str, str] = {
    "list": "list",
    "save-all": "save-all",
    "whitelist-reload": "whitelist reload",
}


def load_or_create_admin_token(token_file: Path) -> str:
    if token_file.is_file():
        token = token_file.read_text(encoding="utf-8").strip()
        if token:
            return token
    token_file.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    token_file.write_text(token + "\n", encoding="utf-8")
    try:
        token_file.chmod(0o600)
    except OSError:
        pass
    return token


def build_api_router(controller: HostController, cfg: AppConfig, admin_token: str) -> APIRouter:
    router = APIRouter()

    def verify_same_origin(request: Request) -> None:
        if request.method in {"GET", "HEAD", "OPTIONS"}:
            return
        origin = request.headers.get("origin")
        if origin is not None and origin not in cfg.host.allowed_origins:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Cross-origin request rejected",
            )

    def require_admin(
        request: Request,
        authorization: str | None = Header(default=None),
        x_admin_token: str | None = Header(default=None),
    ) -> None:
        verify_same_origin(request)
        provided = ""
        if authorization and authorization.lower().startswith("bearer "):
            provided = authorization[7:].strip()
        elif x_admin_token:
            provided = x_admin_token.strip()
        if not provided or not hmac.compare_digest(provided, admin_token):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or missing admin token",
            )

    @router.get("/", include_in_schema=False)
    def serve_dashboard() -> FileResponse:
        index_path = Path(__file__).resolve().parent.parent / "web" / "index.html"
        return FileResponse(index_path)

    @router.get("/api/status", dependencies=[Depends(require_admin)])
    def get_status() -> dict[str, Any]:
        return controller.get_status()

    @router.post(
        "/api/server/start",
        status_code=status.HTTP_202_ACCEPTED,
        dependencies=[Depends(require_admin)],
    )
    def start_server() -> dict[str, Any]:
        try:
            job = controller.enqueue_start(reason="manual")
            return {"job_id": job["id"], "status": job["status"]}
        except ConflictError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    @router.post(
        "/api/server/stop",
        status_code=status.HTTP_202_ACCEPTED,
        dependencies=[Depends(require_admin)],
    )
    def stop_server() -> dict[str, Any]:
        try:
            job = controller.enqueue_stop(snapshot_on_exit=True)
            return {"job_id": job["id"], "status": job["status"]}
        except ConflictError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))

    @router.post(
        "/api/server/restart",
        status_code=status.HTTP_202_ACCEPTED,
        dependencies=[Depends(require_admin)],
    )
    def restart_server() -> dict[str, Any]:
        try:
            job = controller.enqueue_restart()
            return {"job_id": job["id"], "status": job["status"]}
        except ConflictError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))

    @router.post(
        "/api/backups",
        status_code=status.HTTP_202_ACCEPTED,
        dependencies=[Depends(require_admin)],
    )
    def request_backup(body: BackupRequest | None = None) -> dict[str, Any]:
        confirm = bool(body.confirm_maintenance_stop) if body else False
        try:
            job = controller.enqueue_backup(confirm_maintenance_stop=confirm, reason="manual")
            return {"job_id": job["id"], "status": job["status"]}
        except ConflictError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))

    @router.get("/api/backups", dependencies=[Depends(require_admin)])
    def list_backups() -> dict[str, Any]:
        controller.ingest_receipts()
        return {
            "backups": controller.store.list_backups(),
            "last_verified": controller.store.get_last_verified_backup(),
            "last_local": controller.store.get_last_local_backup(),
        }

    @router.get("/api/jobs/{job_id}", dependencies=[Depends(require_admin)])
    def get_job(job_id: str) -> dict[str, Any]:
        job = controller.store.get_job(job_id)
        if not job:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")
        return job

    # --- Whitelist management ---

    @router.get("/api/whitelist", dependencies=[Depends(require_admin)])
    def get_whitelist() -> dict[str, Any]:
        settings = get_editable_settings(cfg.paths.server_dir)
        return {
            "enabled": settings.get("white-list", True),
            "enforce": settings.get("enforce-whitelist", True),
            "online_mode": settings.get("online-mode", False),
            "players": read_whitelist(cfg.paths.server_dir),
        }

    @router.post("/api/whitelist", dependencies=[Depends(require_admin)])
    def add_to_whitelist(body: WhitelistRequest) -> dict[str, Any]:
        try:
            name = validate_username(body.username)
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
        players = add_whitelist_entry(cfg.paths.server_dir, name)
        live_reloaded = False
        if controller.game.is_alive:
            live_reloaded = controller.game.send_command("whitelist reload")
        return {"players": players, "added": name, "live_reloaded": live_reloaded}

    @router.delete("/api/whitelist/{username}", dependencies=[Depends(require_admin)])
    def remove_from_whitelist(username: str) -> dict[str, Any]:
        try:
            name = validate_username(username)
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
        players = remove_whitelist_entry(cfg.paths.server_dir, name)
        live_reloaded = False
        if controller.game.is_alive:
            live_reloaded = controller.game.send_command("whitelist reload")
        return {"players": players, "removed": name, "live_reloaded": live_reloaded}

    # --- Server properties settings ---

    @router.get("/api/settings", dependencies=[Depends(require_admin)])
    def get_settings() -> dict[str, Any]:
        return {
            "settings": get_editable_settings(cfg.paths.server_dir),
            "restart_required_note": "Changes to server.properties take effect after a server restart.",
        }

    @router.put("/api/settings", dependencies=[Depends(require_admin)])
    def update_settings(body: SettingsUpdateRequest) -> dict[str, Any]:
        if not body.settings:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No settings provided")
        try:
            updated = update_server_properties(cfg.paths.server_dir, body.settings)
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
        return {
            "settings": updated,
            "restart_required": controller.game.is_alive,
        }

    # --- Curated safe console actions (no arbitrary commands) ---

    @router.post("/api/console/action", dependencies=[Depends(require_admin)])
    def console_action(body: ConsoleActionRequest) -> dict[str, Any]:
        cmd = SAFE_CONSOLE_ACTIONS.get(body.action)
        if not cmd:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Unknown action. Allowed: {', '.join(sorted(SAFE_CONSOLE_ACTIONS))}",
            )
        if not controller.game.is_alive:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Server is not currently running",
            )
        sent = controller.game.send_command(cmd)
        return {"action": body.action, "sent": sent}

    @router.post("/api/console/command", dependencies=[Depends(require_admin)])
    def console_command(body: ConsoleCommandRequest) -> dict[str, Any]:
        """Send a command strictly to the Minecraft server stdin (never OS shell)."""
        raw = body.command.strip()
        if raw.startswith("/"):
            raw = raw[1:].strip()
        if not raw:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Command cannot be empty")
        if "\n" in raw or "\r" in raw:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Multiline commands are not allowed")
        if len(raw) > 256:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Command must be <= 256 characters")
        if not controller.game.is_alive:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Server is not currently running")
        sent = controller.game.send_command(raw)
        return {"command": raw, "sent": sent}

    return router
