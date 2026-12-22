#!/usr/bin/env bash
# One-command setup on a fresh Linux VPS: installs Docker, asks for Telegram settings, starts the bot.
# Usage (from this folder):  sudo bash deploy.sh
set -euo pipefail
cd "$(dirname "$0")"

if [ "$(id -u)" -ne 0 ]; then
  echo "Please run as root:  sudo bash deploy.sh"; exit 1
fi

# 1. Docker
if ! command -v docker >/dev/null 2>&1; then
  echo "==> Installing Docker..."
  curl -fsSL https://get.docker.com | sh
fi
systemctl enable --now docker >/dev/null 2>&1 || true
if ! docker compose version >/dev/null 2>&1; then
  echo "Docker Compose plugin missing; install docker-compose-plugin and re-run."; exit 1
fi

# 2. Small VPS? Add swap so the Whisper model and the Docker build don't run out of memory.
mem_mb=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)
if [ "$mem_mb" -lt 3000 ] && ! swapon --show | grep -q .; then
  echo "==> Only ${mem_mb} MB RAM: creating a 2 GB swap file..."
  fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile >/dev/null && swapon /swapfile
  grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

# 3. Settings (.env)
if [ ! -f .env ]; then
  echo "==> First-time setup. Your answers are saved to $(pwd)/.env"
  read -rp "Telegram bot token (from @BotFather): " TG
  read -rp "Your Telegram user ID (numbers, comma-separated for several; from @userinfobot): " IDS
  read -rsp "Claude subscription token from \`claude setup-token\` (optional, Enter to skip; input hidden): " AK; echo
  read -rp "Your timezone [Europe/Madrid]: " TZV; TZV=${TZV:-Europe/Madrid}
  read -rp "Main language you speak, e.g. es/en/ru (empty = auto-detect): " LANGV
  cp .env.example .env
  sed -i "s|^TELEGRAM_BOT_TOKEN=.*|TELEGRAM_BOT_TOKEN=${TG}|; s|^ALLOWED_USER_IDS=.*|ALLOWED_USER_IDS=${IDS}|; s|^CLAUDE_CODE_OAUTH_TOKEN=.*|CLAUDE_CODE_OAUTH_TOKEN=${AK}|; s|^TZ=.*|TZ=${TZV}|; s|^WHISPER_LANGUAGE=.*|WHISPER_LANGUAGE=${LANGV}|" .env
  chmod 600 .env
fi

# 4. Build and start (restarts automatically on crash/reboot)
mkdir -p data workspace
echo "==> Building and starting (first build takes a few minutes)..."
docker compose up -d --build

echo
echo "✅ Running. The first start downloads the Whisper model, so give it a minute."
echo "   Follow logs:   docker compose logs -f"
echo "   Restart:       docker compose restart"
echo "   Update code:   git pull && docker compose up -d --build"
echo "   ChatGPT sign-in: docker compose exec agent codex login --device-auth"
echo "   Change settings: nano .env && docker compose up -d"
