# UNO Q Minecraft Host

Self-hosted Minecraft Java Edition (Paper) controller, local dashboard, automated snapshot scheduler, and Google Drive uploader designed for a single **Arduino UNO Q** running Debian (ARM64).

## Architecture

- **Controller (`uno-host.service`)**: Single FastAPI/Uvicorn worker bound to `127.0.0.1:8080`, runs as unprivileged user `uno-host`. Manages Paper child process, SQLite state, and atomic snapshot creation.
- **Paper JVM**: Runs from `/var/lib/uno-host/server/` with fixed G1GC arguments (no shell, RCON disabled).
- **Uploader (`uno-upload.service` + `uno-upload.timer`)**: Separate unprivileged user `uno-upload` owning `/var/lib/uno-upload/rclone.conf`. Copies snapshots to Google Drive (`drive.file` scope), streams archives back through SHA-256 verification, publishes `COMPLETE.json`, and writes atomic receipt JSON files into `/var/lib/uno-host/receipts/`.
- **Dashboard (`web/index.html`)**: Minimal single-page UI accessed via SSH port forwarding.

## 1. Hardware & Debian Checks

After connecting the board via USB-C and configuring Wi-Fi / SSH:

```sh
uname -m
free -h
df -h /var
cat /etc/os-release
java -version
```

## 2. Deployment on the UNO Q

Copy this repository to `/opt/uno-host`, then run:

```sh
sudo bash /opt/uno-host/deploy/install.sh
```

Place your pinned `paper.jar` in `/var/lib/uno-host/server/paper.jar`, verify its SHA-256 checksum, review Minecraft's EULA, and create `eula.txt` (`eula=true`) with ownership `uno-host:uno-host`.

Configure `server.properties` (recommended baseline):
- `online-mode=true`
- `white-list=true`
- `enable-rcon=false`
- `view-distance=5`
- `simulation-distance=3`

Start services:

```sh
sudo systemctl start uno-host.service uno-upload.timer
```

## 3. Admin Dashboard Access

From your PC (replace `USER` and `BOARD_IP`):

```sh
ssh -N -L 8080:127.0.0.1:8080 USER@BOARD_IP
```

Open `http://127.0.0.1:8080` and paste the contents of `/var/lib/uno-host/state/admin.token`.

## 4. Google Drive Setup (`rclone`)

Configure a headless Google Drive remote (`drive.file` scope recommended):

```sh
sudo -u uno-upload rclone --config /var/lib/uno-upload/rclone.conf config
sudo chmod 600 /var/lib/uno-upload/rclone.conf
```

Test upload/download with a small file before relying on scheduled backups.

## 5. Local Recovery Drill

```sh
# 1. Verify checksum and archive safety without modifying live data
uno-host-restore verify archive.tar.gz manifest.json

# 2. Extract into a staging directory to inspect/test on a separate port
uno-host-restore stage archive.tar.gz manifest.json /tmp/restore-test

# 3. Real rollback (stop uno-host.service first!)
sudo systemctl stop uno-host.service
sudo -u uno-host uno-host-restore swap archive.tar.gz manifest.json --confirm
sudo systemctl start uno-host.service
```

The previous live directory is preserved alongside `server/` as `server.rollback-<timestamp>` on the same filesystem.

## 6. Clean Power-off (Charger Cutover)

```sh
sudo systemctl poweroff
```

Wait until shutdown finishes before moving the USB-C cable to a 5 V / 3 A supply.

## Development Tests

```sh
pip install -e ".[dev]"
pytest
```
