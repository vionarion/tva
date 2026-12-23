"""OpenCode provider: ACP over stdio with whichever subscriptions/keys are signed in
(`opencode auth login`)."""

from .acp import run_acp_provider


async def run(agent, chat_id: int, content: list[dict], io, session_id: str | None, model: str):
    """Run OpenCode through ACP with whichever subscriptions/keys are signed in."""
    binary = agent.opencode_cli()
    if not binary:
        raise RuntimeError("OpenCode is not installed")
    return await run_acp_provider(
        agent, chat_id, content, io, session_id, model, provider="opencode", label="OpenCode",
        command=[binary, "acp"],
    )
