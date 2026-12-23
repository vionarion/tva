from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from agent_bot.schedule import Schedule, _cron_ru


@pytest.fixture
def schedule(tmp_path):
    return Schedule(tmp_path / "schedule.db", ZoneInfo("UTC"))


def test_add_and_list_one_off_task(schedule):
    when = schedule.now() + timedelta(minutes=5)
    task = schedule.add(1, "notify", "ping me", when=when)
    assert task["cron"] == ""
    tasks = schedule.tasks()
    assert len(tasks) == 1
    assert tasks[0]["id"] == task["id"]


def test_add_rejects_past_time(schedule):
    with pytest.raises(ValueError):
        schedule.add(1, "notify", "too late", when=schedule.now() - timedelta(minutes=1))


def test_add_rejects_bad_kind(schedule):
    with pytest.raises(ValueError):
        schedule.add(1, "bogus", "x", when=schedule.now() + timedelta(minutes=1))


def test_add_requires_a_time_cron_or_interval(schedule):
    with pytest.raises(ValueError):
        schedule.add(1, "notify", "whenever")


def test_cron_next_time_advances_by_a_day(schedule):
    task = schedule.add(1, "notify", "daily", cron="0 8 * * *")
    after = datetime.fromisoformat(task["next_run"])
    following = schedule.next_time(task, after)
    assert following == after + timedelta(days=1)


def test_repeat_minutes_catches_up_after_downtime(schedule):
    now = schedule.now()
    task = {"cron": "", "repeat_minutes": 10.0, "next_run": (now - timedelta(minutes=35)).isoformat(timespec="seconds")}
    following = schedule.next_time(task, now)
    assert following > now
    assert following <= now + timedelta(minutes=10)


def test_take_due_moves_recurring_and_drops_one_off(schedule):
    one_off = schedule.add(1, "notify", "once", when=schedule.now() + timedelta(seconds=1))
    recurring = schedule.add(1, "notify", "every hour", cron="0 * * * *")
    # Force both due now.
    with schedule._db() as db:
        db.execute("UPDATE tasks SET next_run = ?", (schedule.now().isoformat(timespec="seconds"),))

    due_ids = {t["id"] for t in schedule.take_due()}
    assert due_ids == {one_off["id"], recurring["id"]}
    remaining_ids = {t["id"] for t in schedule.tasks()}
    assert remaining_ids == {recurring["id"]}


def test_set_enabled_and_remove(schedule):
    task = schedule.add(1, "notify", "x", when=schedule.now() + timedelta(minutes=1))
    assert schedule.set_enabled(task["id"], False)
    assert schedule.tasks()[0]["enabled"] == 0
    assert schedule.remove(task["id"])
    assert schedule.tasks() == []


@pytest.mark.parametrize("cron, expected", [
    ("*/30 * * * *", "каждые 30 мин"),
    ("0 8 * * *", "ежедневно в 08:00"),
    ("0 8 * * 1", "пн в 08:00"),
])
def test_cron_ru_common_shapes(cron, expected):
    assert _cron_ru(cron) == expected
