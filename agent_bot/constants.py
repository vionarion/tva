"""Limits, timeouts and paths shared by the bot modules."""

from pathlib import Path

TELEGRAM_LIMIT = 4000
APPROVAL_TIMEOUT = 600  # seconds before an unanswered approval counts as "deny"
PROGRESS_EDIT_INTERVAL = 1.5  # seconds between edits of the "Working…" message
PROGRESS_LINES = 12
HEALTHY_AFTER = 60  # seconds of uptime after which the running commit counts as good
TICK = 20  # seconds between checks of the schedule
SCRIPT_TIMEOUT = 3600  # seconds a scheduled script may run
MAX_PARALLEL_AGENTS = 2  # department agents running at the same time (each is a Codex or Claude Code process)
REPORT_LIMIT = 3500  # characters of script output sent to Telegram
STOP_GRACE = 30  # seconds running turns get to finish on a restart (systemd kills after 90)
RESTART_WAIT = 3600  # seconds a self-update restart waits for running jobs before it goes ahead anyway
APP_DIR = Path(__file__).resolve().parents[1]
REPO_DIR = APP_DIR.parent
