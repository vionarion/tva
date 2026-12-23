"""Scheduled jobs as the bot runs them, and messages held over quiet hours."""

from dataclasses import replace
from datetime import datetime, time, timedelta
from unittest.mock import AsyncMock

from conftest import OWNER


def soon(bot):
    return bot.schedule.now() + timedelta(minutes=1)


async def test_reminder_is_sent(bot):
    task = bot.schedule.add(OWNER, "notify", "drink water", when=soon(bot))
    await bot._run_job(task)
    bot.send.assert_awaited_once_with(OWNER, "⏰ drink water")


async def test_department_job_reports_to_history(bot):
    bot._run_department = AsyncMock(return_value=("ok", "walrus report"))
    task = bot.schedule.add(OWNER, "agent", "count", when=soon(bot), department="news")
    await bot._run_job(task)
    bot._run_department.assert_awaited_once()
    assert bot.history.search("walrus")[0]["source"] == "news"


async def test_job_waits_while_the_limit_is_out(bot):
    bot.agent.limited = lambda: True
    bot._postpone = lambda task: ("postponed", "")
    bot._run_department = AsyncMock()
    await bot._run_job(bot.schedule.add(OWNER, "agent", "count", when=soon(bot), department="news"))
    bot._run_department.assert_not_awaited()


async def test_quiet_hours_queue_and_flush(bot):
    now = datetime.now(bot.config.tz)
    window = ((now - timedelta(hours=1)).time(), (now + timedelta(hours=1)).time())
    bot.config = replace(bot.config, quiet_hours=window)
    await bot.notify_quiet(OWNER, "one")
    await bot.notify_quiet(OWNER, "two")
    bot.send.assert_not_awaited()
    bot.config = replace(bot.config, quiet_hours=(time(0, 0), time(0, 0)))
    await bot._flush_quiet_queue()
    bot.send.assert_awaited_once_with(OWNER, "one\n\ntwo")
