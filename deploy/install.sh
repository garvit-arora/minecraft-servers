#!/usr/bin/env bash
set -euo pipefail

# Installs UNO Q Minecraft Host on Debian (ARM64) with unprivileged users and systemd units.
# Run on the board as root: sudo bash deploy/install.sh

APP_DIR="/opt/uno-host"
ETC_DIR="/etc/uno-host"
HOST_DATA="/var/lib/uno-host"
UPLOAD_DATA="/var/lib/uno-upload"

if [[ "$(id -u)" -ne 0 ]]; then
  echo "Please run as root: sudo bash deploy/install.sh" >&2
  exit 1
fi

echo "[1/5] Creating unprivileged service users..."
id -u uno-host >/dev/null 2>&1 || useradd --system --home-dir "$HOST_DATA" --shell /usr/sbin/nologin uno-host
id -u uno-upload >/dev/null 2>&1 || useradd --system --home-dir "$UPLOAD_DATA" --shell /usr/sbin/nologin uno-upload

echo "[2/5] Creating directories with separated permissions..."
mkdir -p "$APP_DIR" "$ETC_DIR" \
  "$HOST_DATA/server" "$HOST_DATA/state" "$HOST_DATA/outbox" "$HOST_DATA/receipts" \
  "$UPLOAD_DATA"

chown -R uno-host:uno-host "$HOST_DATA"
chmod 750 "$HOST_DATA" "$HOST_DATA/server" "$HOST_DATA/state"
# Outbox readable by uno-host group (so uno-upload can read archives).
chmod 750 "$HOST_DATA/outbox"
# Receipts writable by uno-upload via group membership.
chown uno-host:uno-host "$HOST_DATA/receipts"
chmod 770 "$HOST_DATA/receipts"

# Private rclone config directory for uploader ONLY.
chown -R uno-upload:uno-upload "$UPLOAD_DATA"
chmod 700 "$UPLOAD_DATA"

echo "[3/5] Installing Python virtual environment and package..."
if [[ ! -d "$APP_DIR/.venv" ]]; then
  python3 -m venv "$APP_DIR/.venv"
fi
"$APP_DIR/.venv/bin/pip" install --upgrade pip
"$APP_DIR/.venv/bin/pip" install -e "$APP_DIR"

echo "[4/5] Installing default config (preserving existing)..."
if [[ ! -f "$ETC_DIR/config.toml" ]]; then
  cp "$APP_DIR/config.example.toml" "$ETC_DIR/config.toml"
  chown root:uno-host "$ETC_DIR/config.toml"
  chmod 640 "$ETC_DIR/config.toml"
fi

echo "[5/5] Installing systemd units..."
cp "$APP_DIR/deploy/uno-host.service" /etc/systemd/system/
cp "$APP_DIR/deploy/uno-upload.service" /etc/systemd/system/
cp "$APP_DIR/deploy/uno-upload.timer" /etc/systemd/system/
systemctl daemon-reload
systemctl enable uno-host.service uno-upload.timer

echo "Done! Next steps:"
echo "  1. Place pinned paper.jar in $HOST_DATA/server/paper.jar and review/set eula.txt"
echo "  2. Configure rclone Drive remote into $UPLOAD_DATA/rclone.conf (chown uno-upload:uno-upload, chmod 600)"
echo "  3. Start services: sudo systemctl start uno-host.service uno-upload.timer"
