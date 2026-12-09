#!/usr/bin/env bash
#
# One-shot setup for a fresh Ubuntu 24.04 VPS (DigitalOcean / AWS Lightsail /
# any Ubuntu box).  Run it as the non-root user:
#
#     bash deploy/setup_ubuntu.sh
#
# It installs Python, clones/copies the project, creates the virtualenv,
# installs the dependencies, installs the systemd unit and starts the bot.
#
set -euo pipefail

APP_DIR="$HOME/kalshi15m-alerts"
PY_MIN="3.11"

echo "== 1. system packages =="
sudo apt-get update -y
sudo apt-get install -y python3 python3-venv python3-pip git curl ca-certificates

echo "== 2. project directory =="
mkdir -p "$APP_DIR"
if [ -d "$APP_DIR/.git" ]; then
  cd "$APP_DIR" && git pull --ff-only
else
  echo "Copy the project files into $APP_DIR (or clone your repo there) and re-run this script."
fi
cd "$APP_DIR"

echo "== 3. virtualenv =="
python3 -m venv .venv
./.venv/bin/pip install --upgrade pip
./.venv/bin/pip install -r requirements.txt

echo "== 4. environment file =="
if [ ! -f .env ]; then
  cp .env.example .env
  chmod 600 .env
  echo "Edit $APP_DIR/.env and fill in TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID and PYTH_API_KEY."
else
  echo ".env already exists - leaving it alone."
fi

echo "== 5. folders =="
mkdir -p logs data

echo "== 6. systemd service =="
sudo cp deploy/k15m.service /etc/systemd/system/k15m.service
sudo systemctl daemon-reload
sudo systemctl enable k15m.service

echo "== 7. connectivity check =="
./.venv/bin/python scripts/probe_kalshi.py || true
./.venv/bin/python -m k15m.main --mode probe || true

echo
echo "Start the bot with:   sudo systemctl start k15m"
echo "Watch the log with:   sudo journalctl -u k15m -f"
echo "Restart after edits:  sudo systemctl restart k15m"
