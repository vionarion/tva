"""Every module of the package imports cleanly (catches a broken path after moving code)."""

import importlib
import pkgutil

import agent_bot


def test_all_modules_import():
    names = [m.name for m in pkgutil.walk_packages(agent_bot.__path__, "agent_bot.")]
    assert {"agent_bot.bot", "agent_bot.backends.claude", "agent_bot.handlers.callbacks"} <= set(names)
    for name in names:
        importlib.import_module(name)
