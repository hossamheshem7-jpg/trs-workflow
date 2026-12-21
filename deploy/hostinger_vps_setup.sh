#!/usr/bin/env bash
# ============================================================================
# TRS Workflow — Hostinger VPS installer (Ubuntu 22.04 / 24.04)
#
# Usage (as root, via SSH or hPanel browser terminal):
#   sudo bash hostinger_vps_setup.sh /root/trs-workflow-pythonanywhere.zip
#   sudo bash hostinger_vps_setup.sh /root/trs-workflow-pythonanywhere.zip trs.example.com admin@example.com
#
# Arguments:
#   1) path to the deployment ZIP (contains trs-workflow/ + data/equipment.db)
#   2) optional domain already pointed to this VPS (A record)
#   3) optional email for Let's Encrypt (needed only with a domain)
#
# What it does:
#   - Installs Python 3, venv, Nginx and unzip.
#   - Extracts the app into /opt/trs-workflow.
#   - On updates (existing DB) it backs up data/equipment.db and does NOT
#     overwrite the hosted data/ directory, so the bot token, users and all
#     records are preserved.
#   - Runs the app with Waitress on 127.0.0.1:8000 behind Nginx.
#   - Runs the Telegram bot in polling mode (always-on VPS, no webhook needed).
#   - Optionally enables HTTPS with Let's Encrypt when domain + email are given.
#
# After install:
#   - Site: printed at the end (http://SERVER_IP or https://DOMAIN).
#   - Logs: journalctl -u trs-workflow -f
#   - Stop the bot on your local PC, otherwise two pollers share one token.
# ============================================================================
set -euo pipefail

ZIP="${1:-/root/trs-workflow-pythonanywhere.zip}"
DOMAIN="${2:-}"
EMAIL="${3:-}"
APP_DIR="/opt/trs-workflow"
SERVICE="trs-workflow"

if [ "$(id -u)" -ne 0 ]; then
  echo "[!] Run as root: sudo bash $0 $*" >&2
  exit 1
fi
if [ ! -f "$ZIP" ]; then
  echo "[!] ZIP not found: $ZIP" >&2
  echo "    Upload dist/trs-workflow-pythonanywhere.zip to /root/ first." >&2
  exit 1
fi

echo "[1/7] Installing packages ..."
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y python3 python3-venv python3-pip unzip nginx curl ca-certificates

echo "[2/7] Extracting application ..."
mkdir -p /opt /opt/trs-backups
if [ -f "$APP_DIR/data/equipment.db" ]; then
  STAMP="$(date +%Y%m%d-%H%M%S)"
  cp -a "$APP_DIR/data/equipment.db" "/opt/trs-backups/equipment-$STAMP.db"
  echo "      Existing DB backed up to /opt/trs-backups/equipment-$STAMP.db"
  # Keep hosted database, secret key and imports; update code only.
  unzip -o "$ZIP" -d /opt -x "trs-workflow/data/*"
else
  unzip -o "$ZIP" -d /opt
fi
if [ ! -d "$APP_DIR" ]; then
  echo "[!] Expected $APP_DIR after extraction. Check the ZIP structure." >&2
  exit 1
fi

echo "[3/7] Creating virtualenv and installing requirements ..."
python3 -m venv "$APP_DIR/venv"
"$APP_DIR/venv/bin/pip" install --upgrade pip wheel
"$APP_DIR/venv/bin/pip" install -r "$APP_DIR/requirements.txt"

mkdir -p "$APP_DIR/data"
chown -R www-data:www-data "$APP_DIR"
chmod 700 "$APP_DIR/data"

echo "[4/7] Configuring Nginx ..."
SERVER_NAME="${DOMAIN:-_}"
cat > /etc/nginx/sites-available/trs-workflow <<EOF
server {
    listen 80;
    listen [::]:80;
    server_name $SERVER_NAME;
    client_max_body_size 30m;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_read_timeout 120s;
    }
}
EOF
ln -sf /etc/nginx/sites-available/trs-workflow /etc/nginx/sites-enabled/trs-workflow
rm -f /etc/nginx/sites-enabled/default
nginx -t
systemctl enable nginx >/dev/null 2>&1 || true
systemctl restart nginx

echo "[5/7] Configuring HTTPS (optional) ..."
if [ -n "$DOMAIN" ] && [ -n "$EMAIL" ]; then
  apt-get install -y certbot python3-certbot-nginx
  if certbot --nginx -d "$DOMAIN" --non-interactive --agree-tos -m "$EMAIL" --redirect; then
    echo "      Let's Encrypt certificate installed for $DOMAIN"
  else
    echo "[!] Certbot failed (check the DNS A record). Continuing on HTTP."
  fi
else
  echo "      Skipped (pass domain + email to enable HTTPS)."
fi

COOKIE_SECURE="0"
PUBLIC_URL="http://$(hostname -I | awk '{print $1}')"
if [ -n "$DOMAIN" ]; then
  if [ -f "/etc/letsencrypt/live/$DOMAIN/fullchain.pem" ]; then
    COOKIE_SECURE="1"
    PUBLIC_URL="https://$DOMAIN"
  else
    PUBLIC_URL="http://$DOMAIN"
  fi
fi

echo "[6/7] Creating systemd service ..."
cat > "/etc/systemd/system/$SERVICE.service" <<EOF
[Unit]
Description=TRS Workflow (Flask + Telegram bot)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=www-data
Group=www-data
WorkingDirectory=$APP_DIR
Environment=TRS_HOST=127.0.0.1
Environment=TRS_PORT=8000
Environment=TRS_BOT_MODE=poll
Environment=TRS_BEHIND_PROXY=1
Environment=TRS_COOKIE_SECURE=$COOKIE_SECURE
Environment=TRS_PUBLIC_URL=$PUBLIC_URL
ExecStart=$APP_DIR/venv/bin/python -u run.py
Restart=always
RestartSec=5
TimeoutStopSec=20

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable "$SERVICE"
systemctl restart "$SERVICE"
systemctl reload nginx

if command -v ufw >/dev/null 2>&1; then
  ufw allow OpenSSH >/dev/null 2>&1 || true
  ufw allow 'Nginx Full' >/dev/null 2>&1 || true
  ufw --force enable >/dev/null 2>&1 || true
fi

echo "[7/7] Health check ..."
sleep 3
if curl -fsS http://127.0.0.1:8000/healthz >/dev/null; then
  echo
  echo "=================================================================="
  echo " TRS Workflow is running"
  echo " Site:  $PUBLIC_URL"
  echo " Bot:   polling mode (same token/DB, no rotation)"
  echo " Logs:  journalctl -u $SERVICE -f"
  echo " Stop the bot on your local PC now (avoid duplicate polling)."
  echo "=================================================================="
else
  echo "[!] Health check failed. Inspect: journalctl -u $SERVICE -n 80 --no-pager" >&2
  exit 1
fi
