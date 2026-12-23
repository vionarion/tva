"""Kimi Code provider: ACP over stdio using its subscription sign-in (`/kimi_login`)."""

from .acp import run_acp_provider


async def run(agent, chat_id: int, content: list[dict], io, session_id: str | None, model: str):
    """Run Kimi Code through ACP using its subscription sign-in."""
    binary = agent.kimi_cli()
    if not binary:
        raise RuntimeError("Kimi Code CLI is not installed")
    return await run_acp_provider(
        agent, chat_id, content, io, session_id, model, provider="kimi", label="Kimi Code",
        command=[binary, "acp"],
    )
