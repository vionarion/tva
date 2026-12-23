"""Start-up, graceful stop, deferred self-restart and the last-good commit marker."""

import asyncio
import contextlib
import logging
import signal
import subprocess
import time

from telegram import BotCommand
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    ContextTypes,
)

from .constants import APP_DIR, HEALTHY_AFTER, REPO_DIR, REPORT_LIMIT, RESTART_WAIT, STOP_GRACE, TICK
from .handlers.commands import COMMANDS

log = logging.getLogger(__name__)


class LifecycleMixin:
    def _defer_restart(self, chat_id: int) -> str | None:
        """A self-update restart while background or scheduled jobs run waits until they finish."""
        if not self.active_jobs:
            return None
        self.restart_wanted = (chat_id, time.time())
        return (f"Not restarting right now: {len(self.active_jobs)} background/scheduled jobs are running. "
                f"The restart is queued: the bot restarts by itself once they finish (at most "
                f"{RESTART_WAIT // 60} min) and then reports the result. Tell the user; do not retry the restart.")

    async def _restart_if_idle(self) -> None:
        if not self.restart_wanted or self.stopping:
            return
        chat_id, since = self.restart_wanted
        if (self.active_jobs or self.running) and time.time() - since < RESTART_WAIT:
            return
        self.restart_wanted = None
        log.info("Running the deferred restart")
        provider = self.agent.provider
        self.store.save_pending(
            chat_id, "Обновление бота", self.agent.session_id(chat_id, provider), 0, provider=provider,
        )
        self.store.mark_pending_self_update()  # after the restart the agent reports how it went
        proc = await asyncio.create_subprocess_exec(
            "sudo", "/usr/local/sbin/tva-restart",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        output, _ = await proc.communicate()
        if proc.returncode:
            self.store.clear_pending()
            log.error("Deferred self-restart failed (exit code %s): %s", proc.returncode,
                      output.decode(errors="replace")[-REPORT_LIMIT:])
            with contextlib.suppress(TelegramError):
                await self.send(chat_id, "⚠️ Отложенный перезапуск не прошёл проверку. Причину записал в журнал.")

    async def _post_init(self, application: Application) -> None:
        try:
            await application.bot.set_my_commands([BotCommand(n, d) for n, d in COMMANDS])
        except Exception as e:
            log.warning("Could not set the command menu: %s", e)
        imported = self.schedule.import_reminders(self.config.data_dir / "reminders.json")
        interrupted = self.schedule.mark_interrupted()
        log.info("Schedule: %d tasks (%d imported from reminders.json, %d runs cut off by the restart)",
                 len(self.schedule.tasks()), imported, interrupted)
        # Tasks missed while the bot was down are due, so they run once on this first tick.
        application.job_queue.run_repeating(self._tick, TICK, first=5)
        # Replaces python-telegram-bot's own handlers, whose shutdown would wait for running turns
        # without limit, e.g. a turn waiting for an approval tap, until systemd kills the bot.
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, lambda: asyncio.ensure_future(self._stop_gracefully()))
        application.job_queue.run_once(self._mark_healthy, HEALTHY_AFTER)
        application.job_queue.run_once(self._resume_pending, 2)

    async def _post_shutdown(self, application: Application) -> None:
        for chat_id in list(self.deepseek_login_procs):
            await self._stop_deepseek_login(chat_id)

    async def _resume_pending(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        """A turn cut off by a restart (crash or self-update) gets one automatic retry."""
        pending = self.store.load_pending()
        self.store.clear_pending()
        if not pending or pending.get("attempt", 0) >= 1:
            return
        chat_id = pending["chat_id"]
        if pending.get("self_update"):
            note = "🔁 Перезапуск после обновления, проверяю результат…"
            prompt = "Перезапуск после обновления прошёл, коротко сообщи пользователю итог."
        else:
            note = "🔁 Бот перезапустился посреди задачи, продолжаю…"
            prompt = ("Бот перезапустился посреди этой задачи. Проверь, что уже сделано, и доделай.\n"
                      f"Исходный запрос пользователя:\n{pending.get('text', '')}")
        with contextlib.suppress(TelegramError):
            await self.send(chat_id, note)
        await self.run_turn(
            chat_id, prompt, voice=False, attempt=pending.get("attempt", 0) + 1,
            provider=pending.get("provider", "codex"),
        )

    async def _stop_gracefully(self) -> None:
        if self.stopping:
            return
        self.stopping = True
        for future in self.approvals.values():  # nobody can tap them in time
            if not future.done():
                future.set_result(False)
        work = [*self.running.values(), *self.active_jobs.values()]
        log.info("Stopping: waiting up to %d s for %d running turns and jobs", STOP_GRACE, len(work))
        if work:
            _, unfinished = await asyncio.wait(work, timeout=STOP_GRACE)
            for task in unfinished:
                task.cancel()
            if unfinished:
                await asyncio.wait(unfinished, timeout=10)
        self.application.stop_running()

    async def _mark_healthy(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Record the running commit as the rollback target (native install only, see native/)."""
        if not (REPO_DIR / ".git").exists():
            return  # Docker image: no git checkout
        try:
            git = ["git", "-C", str(REPO_DIR)]
            dirty = subprocess.run([*git, "status", "--porcelain", "--", str(APP_DIR)],
                                   capture_output=True, text=True, check=True).stdout.strip()
            if dirty:
                return  # running uncommitted code: not something a rollback can return to
            head = subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout
            (self.config.data_dir / "last_good_commit").write_text(head.strip() + "\n")
        except (OSError, subprocess.CalledProcessError) as e:
            log.warning("Could not record the healthy commit: %s", e)
