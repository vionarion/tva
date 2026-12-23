#!/usr/bin/env bash
# Take root-level rights away from the bot's user, leaving only the self-restart helper.
#   sudo bash restrict-user.sh           # report only: shows what would change
#   sudo bash restrict-user.sh --apply   # make the changes (backups in /root/sudoers-backup-*)
# Set BOT_USER for a user other than "claude".
set -euo pipefail

RUN_AS=${BOT_USER:-claude}
APPLY=false
FORCE=false
for arg in "$@"; do
  case "$arg" in
    --apply) APPLY=true ;;
    --force) FORCE=true ;;
    *) echo "Unknown option: $arg"; exit 1 ;;
  esac
done
# Groups whose members can become root: sudo/admin/wheel via sudo, the rest directly.
ROOT_GROUPS="sudo admin wheel docker lxd disk"
OUR_RULE=/etc/sudoers.d/telegram-voice-agent

if [ "$(id -u)" -ne 0 ]; then
  echo "Please run as root:  sudo bash $0"; exit 1
fi
id "$RUN_AS" >/dev/null 2>&1 || { echo "No user $RUN_AS."; exit 1; }

# 1. What the user has now
groups_found=()
for g in $ROOT_GROUPS; do
  if id -nG "$RUN_AS" | tr ' ' '\n' | grep -qx "$g"; then groups_found+=("$g"); fi
done
mapfile -t rule_files < <(grep -lE "^[[:space:]]*${RUN_AS}[[:space:]]" /etc/sudoers.d/* 2>/dev/null | grep -vx "$OUR_RULE" || true)
main_rules=$(grep -nE "^[[:space:]]*${RUN_AS}[[:space:]]" /etc/sudoers || true)

echo "User $RUN_AS"
echo "  root-level groups:     ${groups_found[*]:-none}"
for f in "${rule_files[@]}"; do
  echo "  sudo rules in $f:"; grep -E "^[[:space:]]*${RUN_AS}[[:space:]]" "$f" | sed 's/^/      /'
done
[ -n "$main_rules" ] && { echo "  sudo rules in /etc/sudoers (edit by hand with visudo):"; echo "$main_rules" | sed 's/^/      /'; }
[ -f "$OUR_RULE" ] && echo "  kept: $(cat "$OUR_RULE")"

# Things that would break: scheduled jobs of this user that call sudo or docker.
cron_hits=$(crontab -u "$RUN_AS" -l 2>/dev/null | grep -vE '^[[:space:]]*#' | grep -E '\b(sudo|docker)\b' || true)
if [ -n "$cron_hits" ]; then
  echo
  echo "!! These crontab lines of $RUN_AS use sudo or docker and will stop working:"
  echo "$cron_hits" | sed 's/^/      /'
fi

if [ ${#groups_found[@]} -eq 0 ] && [ ${#rule_files[@]} -eq 0 ]; then
  echo
  echo "Nothing to remove${main_rules:+ here (see /etc/sudoers above)}."
  exit 0
fi

# 2. Don't lock the server's owner out of root.
other_admins=$(for g in sudo admin wheel; do getent group "$g" || true; done \
  | cut -d: -f4 | tr ',' '\n' | awk -v u="$RUN_AS" 'NF && $0 != u' | sort -u | tr '\n' ' ')
root_keys=$( [ -s /root/.ssh/authorized_keys ] && echo yes || echo no )
root_password=$(passwd -S root 2>/dev/null | awk '{print $2}')
echo
echo "Other ways to get root afterwards: admins: ${other_admins:-none}; root SSH key: $root_keys; root password: $([ "$root_password" = P ] && echo set || echo not set)"
if [ -z "$other_admins" ] && [ "$root_keys" = no ] && [ "$root_password" != P ]; then
  echo "!! No other way to become root was found. Applying this could lock you out of administering the server."
  if $APPLY && ! $FORCE; then
    echo "   Add another admin user first (adduser admin && usermod -aG sudo admin), or re-run with --apply --force."
    exit 1
  fi
fi

if ! $APPLY; then
  echo
  echo "Report only. To make these changes:  sudo bash $0 --apply"
  exit 0
fi

# 3. Apply, with backups
backup=/root/sudoers-backup-$(date +%Y%m%d-%H%M%S)
mkdir -p "$backup"
for g in "${groups_found[@]}"; do
  gpasswd -d "$RUN_AS" "$g" >/dev/null
  echo "Removed $RUN_AS from group $g"
done
for f in "${rule_files[@]}"; do
  cp -a "$f" "$backup/"
  sed -i -E "s/^([[:space:]]*${RUN_AS}[[:space:]].*)$/# disabled by restrict-user.sh: \1/" "$f"
  echo "Disabled $RUN_AS rules in $f (backup in $backup)"
done
if ! visudo -cq; then
  echo "!! sudoers check failed; restoring the backups."
  cp -a "$backup"/* /etc/sudoers.d/
  exit 1
fi

# Running processes keep their old groups until they restart.
systemctl try-restart telegram-voice-agent 2>/dev/null || true
echo
echo "Done. What $RUN_AS may run as root now:"
sudo -l -U "$RUN_AS" | sed -n '/may run/,$p' | sed 's/^/  /'
echo "Open SSH sessions of $RUN_AS keep their old groups until they log out."
