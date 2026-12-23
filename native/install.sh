#!/usr/bin/env bash
# Run the bot natively (systemd, no Docker) so it can edit and restart itself.
# Usage, from the repository:  sudo bash native/install.sh
#
# - runs the bot as an unprivileged user (default "claude", created if missing)
# - puts the repository in that user's home, moving over .env, data/ and workspace/
#   from a Docker install, and stops the Docker container
# - installs the systemd service, the self-restart helper and the automatic rollback
set -euo pipefail

RUN_AS=${BOT_USER:-claude}
SERVICE=telegram-voice-agent
SRC_APP=$(cd "$(dirname "$0")/.." && pwd)
SRC_REPO=$(git -C "$SRC_APP" rev-parse --show-toplevel)
APP_REL=${SRC_APP#"$SRC_REPO"}   # empty when the bot is at the repository root

if [ "$(id -u)" -ne 0 ]; then
  echo "Please run as root:  sudo bash $0"; exit 1
fi

# 1. System packages and the bot's user
echo "==> Installing system packages..."
apt-get update -qq
apt-get install -y -qq python3 python3-venv python3-pip git curl wget jq nano unzip procps ca-certificates nodejs >/dev/null
if ! command -v npm >/dev/null 2>&1; then
  apt-get install -y -qq npm >/dev/null
fi
npm install --global @openai/codex@latest
CODEX_BIN=$(command -v codex)
if [ -z "$CODEX_BIN" ]; then
  echo "Codex CLI was installed but is not on PATH."; exit 1
fi
python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' || { echo "Python 3.10+ is required."; exit 1; }
if ! id "$RUN_AS" >/dev/null 2>&1; then
  echo "==> Creating user $RUN_AS..."
  useradd -m -s /bin/bash "$RUN_AS"
fi
usermod -aG systemd-journal "$RUN_AS"
HOME_DIR=$(getent passwd "$RUN_AS" | cut -d: -f6)
# runuser keeps root's HOME; pip and git need the user's own.
as_user() { runuser -u "$RUN_AS" -- env HOME="$HOME_DIR" "$@"; }

# 2. The repository, in the bot user's home
REPO=$HOME_DIR/$(basename "$SRC_REPO")
APP=$REPO$APP_REL
if [ "$SRC_REPO" != "$REPO" ]; then
  if [ -e "$REPO" ]; then
    echo "$REPO already exists; move it away or run this script from it."; exit 1
  fi
  echo "==> Copying the repository to $REPO..."
  cp -a "$SRC_REPO" "$REPO"
fi
chown -R "$RUN_AS:$RUN_AS" "$REPO"
if ! as_user git -C "$REPO" config user.name >/dev/null; then
  as_user git -C "$REPO" config user.name "Telegram agent"
  as_user git -C "$REPO" config user.email "agent@$(hostname)"
fi

# 3. Stop the Docker version: two bots on one token would fight over Telegram updates.
if command -v docker >/dev/null 2>&1 && [ -n "$(docker ps -q -f name='^telegram-voice-agent$')" ]; then
  echo "==> Stopping the Docker container..."
  docker stop telegram-voice-agent >/dev/null
  docker update --restart=no telegram-voice-agent >/dev/null
fi

# 4. Settings and data (copied from the Docker install when the repository moved)
for item in .env data workspace; do
  if [ ! -e "$APP/$item" ] && [ -e "$SRC_APP/$item" ]; then
    cp -a "$SRC_APP/$item" "$APP/$item"
  fi
done
if [ ! -f "$APP/.env" ]; then
  cp "$APP/.env.example" "$APP/.env"
  echo "!! Created $APP/.env from the example: fill in your tokens, then: systemctl restart $SERVICE"
fi
mkdir -p "$APP/data/codex" "$APP/data/claude" "$APP/workspace"
chmod 600 "$APP/.env"
chown -R "$RUN_AS:$RUN_AS" "$APP/.env" "$APP/data" "$APP/workspace"
if [ ! -f "$APP/workspace/AGENTS.md" ]; then
  if [ -f "$APP/workspace/CLAUDE.md" ]; then
    cp "$APP/workspace/CLAUDE.md" "$APP/workspace/AGENTS.md"
  else
    sed "s|@APP@|$APP|g; s|@REPO@|$REPO|g; s|@USER@|$RUN_AS|g" "$APP/native/AGENTS.md" > "$APP/workspace/AGENTS.md"
  fi
  chown "$RUN_AS:$RUN_AS" "$APP/workspace/AGENTS.md"
else
  echo "Note: $APP/workspace/AGENTS.md exists; see native/AGENTS.md for self-update instructions."
fi
# Claude Code reads CLAUDE.md instead of AGENTS.md.
if [ ! -f "$APP/workspace/CLAUDE.md" ]; then
  sed "s|@APP@|$APP|g; s|@REPO@|$REPO|g; s|@USER@|$RUN_AS|g" "$APP/native/CLAUDE.md" > "$APP/workspace/CLAUDE.md"
  chown "$RUN_AS:$RUN_AS" "$APP/workspace/CLAUDE.md"
fi

# 5. Python environment
echo "==> Installing Python packages (first time takes a few minutes)..."
as_user python3 -m venv "$APP/.venv"
as_user "$APP/.venv/bin/pip" install -q --disable-pip-version-check -r "$APP/requirements.txt"

# 6. systemd units, the restart helper and the rollback
fill() { sed "s|@APP@|$APP|g; s|@REPO@|$REPO|g; s|@USER@|$RUN_AS|g" "$1" > "$2"; }
fill "$APP/native/$SERVICE.service" "/etc/systemd/system/$SERVICE.service"
fill "$APP/native/$SERVICE-rollback.service" "/etc/systemd/system/$SERVICE-rollback.service"
fill "$APP/native/tva-restart" /usr/local/sbin/tva-restart
fill "$APP/native/tva-rollback" /usr/local/sbin/tva-rollback
fill "$APP/native/tva-rollback-manual" /usr/local/sbin/tva-rollback-manual
chown root:root /usr/local/sbin/tva-restart /usr/local/sbin/tva-rollback /usr/local/sbin/tva-rollback-manual
chmod 755 /usr/local/sbin/tva-restart /usr/local/sbin/tva-rollback /usr/local/sbin/tva-rollback-manual

# The bot may run exactly one root command: the checked, delayed restart of itself.
SUDOERS=/etc/sudoers.d/$SERVICE
printf '%s ALL=(root) NOPASSWD: /usr/local/sbin/tva-restart, /usr/local/sbin/tva-rollback-manual\n' "$RUN_AS" > "$SUDOERS.tmp"
chmod 440 "$SUDOERS.tmp"
visudo -cqf "$SUDOERS.tmp" && mv "$SUDOERS.tmp" "$SUDOERS"

# The commit installed now is the first rollback target.
as_user git -C "$REPO" rev-parse HEAD > "$APP/data/last_good_commit"
chown "$RUN_AS:$RUN_AS" "$APP/data/last_good_commit"

systemctl daemon-reload
systemctl enable "$SERVICE" >/dev/null
systemctl restart "$SERVICE"
sleep 5
systemctl --no-pager status "$SERVICE" | head -n 12

echo
echo "==> Root-level rights of $RUN_AS (the bot should have none besides tva-restart):"
BOT_USER=$RUN_AS bash "$APP/native/restrict-user.sh" || true

echo
echo "✅ Running natively as user $RUN_AS from $APP"
echo "   Logs:     journalctl -u $SERVICE -f"
echo "   Restart:  systemctl restart $SERVICE"
echo "   The bot updates itself with: sudo /usr/local/sbin/tva-restart"
echo "   (instructions for it: $APP/workspace/AGENTS.md and CLAUDE.md)"
echo "   Sign in with ChatGPT as $RUN_AS: sudo -u $RUN_AS env CODEX_HOME=$APP/data/codex $CODEX_BIN login --device-auth"
echo "   Optional Claude provider: put CLAUDE_CODE_OAUTH_TOKEN (from \`claude setup-token\`) in $APP/.env"
