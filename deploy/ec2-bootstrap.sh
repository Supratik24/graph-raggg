#!/usr/bin/env bash
# One-time host setup for Ubuntu 24.04 (run as the default `ubuntu` user with sudo):
#   curl -fsSL <raw url>/deploy/ec2-bootstrap.sh | bash     (or copy it over and run it)
# Installs Docker + compose plugin + AWS CLI, adds swap, enables security updates
# and installs the nightly backup cron. Idempotent; safe to re-run.
set -euo pipefail

APP_DIR=/opt/vaidya
APP_USER="${SUDO_USER:-$USER}"

sudo apt-get update -y
sudo apt-get install -y ca-certificates curl gnupg unzip unattended-upgrades git

# --- Docker (official repo) ---
if ! command -v docker >/dev/null; then
  sudo install -m 0755 -d /etc/apt/keyrings
  curl -fsSL https://download.docker.com/linux/ubuntu/gpg | sudo gpg --dearmor -o /etc/apt/keyrings/docker.gpg
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo "$VERSION_CODENAME") stable" \
    | sudo tee /etc/apt/sources.list.d/docker.list >/dev/null
  sudo apt-get update -y
  sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
fi
sudo usermod -aG docker "$APP_USER"

# --- AWS CLI v2 (for backups) ---
if ! command -v aws >/dev/null; then
  tmp="$(mktemp -d)"
  curl -fsSL "https://awscli.amazonaws.com/awscli-exe-linux-$(uname -m).zip" -o "$tmp/awscli.zip"
  unzip -q "$tmp/awscli.zip" -d "$tmp"
  sudo "$tmp/aws/install"
  rm -rf "$tmp"
fi

# --- 2 GB swap: the Next.js build and Chroma peak above what 4 GB leaves free ---
if ! swapon --show | grep -q /swapfile; then
  sudo fallocate -l 2G /swapfile
  sudo chmod 600 /swapfile
  sudo mkswap /swapfile
  sudo swapon /swapfile
  echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
fi

# --- Automatic security updates ---
sudo dpkg-reconfigure -f noninteractive unattended-upgrades

# --- App dir + nightly backup (03:00 UTC) ---
sudo mkdir -p "$APP_DIR"
sudo chown "$APP_USER":"$APP_USER" "$APP_DIR"
echo "0 3 * * * $APP_USER bash $APP_DIR/deploy/backup.sh >> /var/log/vaidya-backup.log 2>&1" \
  | sudo tee /etc/cron.d/vaidya-backup >/dev/null
sudo touch /var/log/vaidya-backup.log && sudo chown "$APP_USER" /var/log/vaidya-backup.log

echo "Done. Log out and back in (docker group), then clone the repo into $APP_DIR."
