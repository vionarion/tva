"""Grok Build provider: ACP over stdio using the SuperGrok sign-in (`/grok_login`)."""

from .acp import run_acp_provider


async def run(agent, chat_id: int, content: list[dict], io, session_id: str | None, model: str):
    """Run Grok Build through ACP over stdio using the SuperGrok sign-in."""
    binary = agent.grok_cli()
    if not binary:
        raise RuntimeError("Grok Build is not installed")
    return await run_acp_provider(
        agent, chat_id, content, io, session_id, model, provider="grok", label="Grok Build",
        command=[binary, "agent", "stdio"],
    )
