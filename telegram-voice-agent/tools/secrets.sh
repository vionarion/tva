#!/bin/bash
# Encrypted secrets (age), kept outside git: ~/.config/tva/secrets.env.age
#   tools/secrets.sh list          names only
#   tools/secrets.sh set NAME      new value from stdin (hidden prompt in a terminal)
#   tools/secrets.sh unset NAME
# Restart the bot afterwards to apply.
set -euo pipefail
D=${TVA_SECRETS_DIR:-$HOME/.config/tva}; AGE=$HOME/.local/bin/age
dec() { [ -f "$D/secrets.env.age" ] && "$AGE" -d -i "$D/secrets.key" "$D/secrets.env.age" || true; }
enc() { "$AGE" -r "$("$HOME/.local/bin/age-keygen" -y "$D/secrets.key")" -o "$D/secrets.env.age.tmp" && mv "$D/secrets.env.age.tmp" "$D/secrets.env.age"; chmod 600 "$D/secrets.env.age"; }
case "${1:-}" in
  list) dec | cut -d= -f1 ;;
  set) [ -n "${2:-}" ] || exit 2; if [ -t 0 ]; then read -rsp "$2: " v; echo; else read -r v; fi
       { dec | grep -v "^$2=" || true; echo "$2=$v"; } | enc ;;
  unset) { dec | grep -v "^$2=" || true; } | enc ;;
  *) echo "usage: $0 list|set NAME|unset NAME" >&2; exit 2 ;;
esac
