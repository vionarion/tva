"""DeepSeek Harness provider: ACP over stdio using its signed-in account (`/deepseek_login`)."""

from .acp import run_acp_provider


async def run(agent, chat_id: int, content: list[dict], io, session_id: str | None, model: str):
    """Run DeepSeek Harness through its ACP profile using the signed-in account."""
    binary = agent.deepseek_harness_cli()
    if not binary:
        raise RuntimeError("DeepSeek Harness is not installed")
    return await run_acp_provider(
        agent, chat_id, content, io, session_id, model, provider="deepseek_harness", label="DeepSeek Harness",
        command=[binary, "--profile", "acp"],
        extra_env={"DSH_HOME": str(agent.deepseek_harness_home())},
    )
