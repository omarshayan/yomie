#!/usr/bin/env bash
# One-shot bootstrap for a fresh Ubuntu 24.04 droplet.
# Run this AS ROOT on the box after cloning the repo into /root/nihongo.
set -euo pipefail

cd "$(dirname "$0")/.."  # repo root, regardless of folder name

echo "==> Updating system..."
apt-get update -y
apt-get upgrade -y

echo "==> Installing Docker..."
if ! command -v docker >/dev/null 2>&1; then
    curl -fsSL https://get.docker.com | sh
fi

echo "==> Installing useful tools..."
apt-get install -y ufw fail2ban

echo "==> Configuring firewall..."
ufw default deny incoming
ufw default allow outgoing
ufw allow 22/tcp     # SSH
ufw allow 80/tcp     # HTTP (Caddy redirects to HTTPS)
ufw allow 443/tcp    # HTTPS
ufw --force enable

echo "==> Checking .env file..."
if [ ! -f .env ]; then
    echo "ERROR: /root/nihongo/.env not found. Create it before running this script."
    echo "See deploy/env.example for the template."
    exit 1
fi

echo "==> Building and starting services..."
docker compose up -d --build

echo ""
echo "==> Done. Services starting up."
echo "==> Watch logs with:  docker compose logs -f"
echo "==> Your app will be at: https://$(grep ^DOMAIN .env | cut -d= -f2)"
echo "==> First HTTPS cert can take 30-60 seconds to issue."
