"""Shell commands wait for a button tap before they run."""

import asyncio

import pytest
from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny
from conftest import OWNER, make_context, make_update

from agent_bot import telegram_io
from agent_bot.backends import claude
from agent_bot.backends.common import SERIOUS_COMMAND


async def ask(bot, answer=None):
    io = telegram_io.TelegramIO(bot, OWNER)
    waiting = asyncio.create_task(io.ask_approval("ls"))
    while not bot.approvals:
        await asyncio.sleep(0)
    approval_id = next(iter(bot.approvals))
    if answer:
        await bot.on_approval(make_update(data=f"{answer}:{approval_id}"), make_context())
    return await waiting


@pytest.mark.parametrize("answer, expected", [("ok", True), ("no", False)])
async def test_tap_decides(bot, answer, expected):
    assert await ask(bot, answer) is expected
    assert bot.approvals == {}


async def test_no_answer_means_no(bot, monkeypatch):
    monkeypatch.setattr(telegram_io, "APPROVAL_TIMEOUT", 0.01)
    assert await ask(bot) is False


async def test_stale_button(bot):
    update = make_update(data="ok:gone")
    await bot.on_approval(update, make_context())
    update.callback_query.answer.assert_awaited_once_with("Expired")


@pytest.mark.parametrize("command", [
    "rm -rf /tmp/x", "git push --force", "git reset --hard", "sudo systemctl stop nginx", "docker compose down",
    "DROP TABLE users", "reboot",
])
def test_serious_commands(command):
    assert SERIOUS_COMMAND.search(command)


@pytest.mark.parametrize("command", ["ls -la", "git status", "git push", "systemctl status nginx", "rm file.txt"])
def test_ordinary_commands(command):
    assert not SERIOUS_COMMAND.search(command)


class FakeIO:
    def __init__(self, approve):
        self.approve, self.asked = approve, []

    async def ask_approval(self, command):
        self.asked.append(command)
        return self.approve

    async def progress(self, line):
        pass


def guard(bot, io, fallback=False, model="claude-sonnet-5-6"):
    options = claude._options(bot.agent, OWNER, io, None, model, fallback, None, None, None, False, False)
    return options.can_use_tool


@pytest.mark.parametrize("approve, result", [(True, PermissionResultAllow), (False, PermissionResultDeny)])
async def test_claude_bash_asks(bot, approve, result):
    io = FakeIO(approve)
    assert isinstance(await guard(bot, io)("Bash", {"command": "ls"}, None), result)
    assert io.asked == ["ls"]


async def test_claude_without_confirmation_runs_at_once(make_bot):
    io = FakeIO(False)
    can_use = guard(make_bot(confirm_commands=False), io)
    assert isinstance(await can_use("Bash", {"command": "ls"}, None), PermissionResultAllow)
    assert io.asked == []


async def test_backup_model_cannot_change_or_restart_the_bot(make_bot):
    bot = make_bot(confirm_commands=False, openrouter_api_key="test")
    io = FakeIO(True)
    can_use = guard(bot, io, fallback=True, model="some/model")
    assert isinstance(await can_use("Edit", {"file_path": str(bot.config.workspace_dir.parent / "agent_bot" / "bot.py")}, None), PermissionResultDeny)
    assert isinstance(await can_use("Bash", {"command": "sudo tva-restart"}, None), PermissionResultDeny)
    assert isinstance(await can_use("Bash", {"command": "ls"}, None), PermissionResultAllow)
    assert io.asked == ["ls"]
