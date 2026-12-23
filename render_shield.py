"""Lightweight 24/7 Render HTTP shield / status gateway for begarvit.tech.

Note: Render web services serve HTTP/HTTPS only (not raw Minecraft TCP 25565).
This service provides:
  - /healthz      (always-on Render health check)
  - /             (clean formal status & connection portal for begarvit.tech)
  - /api/public-status (optional proxy to a tunneled UNO Q status endpoint if configured)
"""

from __future__ import annotations

from datetime import datetime, timezone
import os

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse
import httpx

app = FastAPI(title="begarvit.tech Minecraft Shield", version="0.1.0")

DOMAIN = os.environ.get("MC_DOMAIN", "mc.begarvit.tech")
BACKEND_STATUS_URL = os.environ.get("UNO_STATUS_URL", "").strip()
BACKEND_TOKEN = os.environ.get("UNO_STATUS_TOKEN", "").strip()


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {
        "status": "ok",
        "service": "minecraft-shield",
        "time": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
    }


@app.get("/api/public-status")
async def public_status() -> JSONResponse:
    if not BACKEND_STATUS_URL:
        return JSONResponse(
            {
                "online": False,
                "mode": "shield-only",
                "server_address": DOMAIN,
                "note": "UNO_STATUS_URL is not configured yet on Render.",
            }
        )
    headers = {"X-Admin-Token": BACKEND_TOKEN} if BACKEND_TOKEN else {}
    try:
        async with httpx.AsyncClient(timeout=4.0) as client:
            res = await client.get(BACKEND_STATUS_URL, headers=headers)
        if res.status_code != 200:
            return JSONResponse({"online": False, "server_address": DOMAIN, "error": f"upstream {res.status_code}"})
        data = res.json()
        return JSONResponse(
            {
                "online": data.get("actual_state") == "running",
                "state": data.get("actual_state"),
                "players_online": data.get("metrics", {}).get("player_count"),
                "paper_build": data.get("paper_build"),
                "server_address": DOMAIN,
            }
        )
    except Exception:
        return JSONResponse({"online": False, "server_address": DOMAIN, "error": "node unreachable"})


@app.get("/", response_class=HTMLResponse)
def landing() -> str:
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{DOMAIN} — Server Status</title>
  <style>
    body {{
      margin: 0; font-family: Inter, system-ui, sans-serif;
      background: #0b0e14; color: #e6ebf5;
      display: grid; place-items: center; min-height: 100vh; padding: 24px;
    }}
    .card {{
      width: 100%; max-width: 480px; background: #121722;
      border: 1px solid #252f42; border-radius: 12px; padding: 28px;
    }}
    h1 {{ margin: 0 0 6px; font-size: 20px; }}
    .sub {{ color: #8b98b0; font-size: 13.5px; margin-bottom: 20px; }}
    .row {{
      display: flex; justify-content: space-between; align-items: center;
      padding: 10px 0; border-top: 1px solid #252f42; font-size: 14px;
    }}
    .mono {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; color: #93c5fd; }}
    .badge {{
      padding: 2px 10px; border-radius: 999px; font-size: 12px; font-weight: 600;
      background: #181f2e; color: #8b98b0; border: 1px solid #252f42;
    }}
    .badge.ok {{ background: rgba(34,197,94,.14); color: #86efac; border-color: rgba(34,197,94,.35); }}
    .badge.err {{ background: rgba(239,68,68,.14); color: #fca5a5; border-color: rgba(239,68,68,.35); }}
  </style>
</head>
<body>
  <div class="card">
    <h1>{DOMAIN}</h1>
    <div class="sub">Minecraft Java Edition status gateway (Arduino UNO Q)</div>
    <div class="row"><span>Server Status</span><span class="badge" id="status">Checking…</span></div>
    <div class="row"><span>Address</span><span class="mono">{DOMAIN}</span></div>
    <div class="row"><span>Players Online</span><span id="players">—</span></div>
    <div class="row"><span>Build</span><span class="mono" id="build">Paper 1.21.4</span></div>
  </div>
  <script>
    async function load() {{
      try {{
        const r = await fetch('/api/public-status');
        const d = await r.json();
        const s = document.getElementById('status');
        if (d.online) {{ s.textContent = 'Online'; s.className = 'badge ok'; }}
        else {{ s.textContent = d.mode === 'shield-only' ? 'Standby' : 'Offline'; s.className = 'badge err'; }}
        document.getElementById('players').textContent = d.players_online == null ? '—' : d.players_online;
        if (d.paper_build) document.getElementById('build').textContent = 'Paper ' + d.paper_build;
      }} catch (e) {{
        document.getElementById('status').textContent = 'Unavailable';
      }}
    }}
    load();
    setInterval(load, 15000);
  </script>
</body>
</html>"""
