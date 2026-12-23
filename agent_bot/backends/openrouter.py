"""OpenRouter provider: a manually selected paid backup, called through its REST API."""

import asyncio
import json
import logging
import time
from types import SimpleNamespace

import httpx

from ..tools import CUSTOM_TOOLS
from .common import SYSTEM_PROMPT, _describe_tool, _tool_reaction, _trim_history

log = logging.getLogger(__name__)


async def run(agent, chat_id: int, content: list[dict], io, session_id: str | None, model: str):
    """Run a manually selected OpenRouter model; API spend is limited by its configured key."""
    if not agent.config.openrouter_api_key:
        raise RuntimeError("OpenRouter is not configured")

    prompt_parts = [b.get("text", "") for b in content if b.get("type") == "text"]
    if any(b.get("type") == "image" for b in content):
        prompt_parts.append("An image was attached, but this OpenRouter backup currently receives text only.")
    history = _trim_history(agent.store.load_openrouter_history(chat_id))
    messages = history + [{"role": "user", "content": "\n\n".join(prompt_parts)}]
    agent.store.save_openrouter_history(chat_id, messages)
    tool_specs = [s for s in CUSTOM_TOOLS if s["name"] != "run_in_background"]
    tools = [{
        "type": "function",
        "function": {"name": s["name"], "description": s["description"], "parameters": s["input_schema"]},
    } for s in tool_specs]
    started = time.monotonic()
    total_usage = {"input_tokens": 0, "output_tokens": 0}
    final_text = ""
    failure = ""
    turns = 0

    async def complete(client: httpx.AsyncClient) -> dict:
        # Thinking models spend part of max_tokens on reasoning, so keep it roomy; network
        # hiccups, 429 and 5xx are retried a couple of times before giving up.
        for attempt in range(3):
            try:
                response = await client.post(
                    "https://openrouter.ai/api/v1/chat/completions",
                    headers={"Authorization": f"Bearer {agent.config.openrouter_api_key}"},
                    json={
                        "model": model,
                        "messages": [{
                            "role": "system",
                            "content": SYSTEM_PROMPT + "\n\nFor this OpenRouter provider, only the declared Telegram actions are available; there is no shell, filesystem, or web-search access.",
                        }, *messages],
                        "tools": tools,
                        "tool_choice": "auto",
                        "max_tokens": 8192,
                    },
                )
                response.raise_for_status()
                data = response.json()
                if not data.get("choices"):
                    raise RuntimeError("OpenRouter returned no response")
                return data
            except (httpx.TransportError, httpx.HTTPStatusError, RuntimeError, ValueError) as exc:
                retryable = not isinstance(exc, httpx.HTTPStatusError) or (
                    exc.response.status_code == 429 or exc.response.status_code >= 500
                )
                if not retryable or attempt == 2:
                    raise
                log.warning("OpenRouter attempt %d failed (%s), retrying", attempt + 1, type(exc).__name__)
                await asyncio.sleep(2 * (attempt + 1))
        raise RuntimeError("unreachable")

    try:
        async with httpx.AsyncClient(timeout=120) as client:
            continuations = 0
            for _ in range(8):
                data = await complete(client)
                turns += 1
                usage = data.get("usage") or {}
                total_usage["input_tokens"] += int(usage.get("prompt_tokens", 0) or 0)
                total_usage["output_tokens"] += int(usage.get("completion_tokens", 0) or 0)
                choices = data.get("choices") or []
                if not choices:
                    raise RuntimeError("OpenRouter returned no response")
                message = choices[0].get("message") or {}
                tool_calls = message.get("tool_calls") or []
                messages.append(message)
                if not tool_calls:
                    final_text += str(message.get("content") or "")
                    # Cut off by the token limit: ask the model to finish instead of sending half a word.
                    if choices[0].get("finish_reason") == "length" and continuations < 2:
                        continuations += 1
                        messages.append({"role": "user", "content": "Продолжи ответ ровно с того места, где он оборвался, без повторов."})
                        continue
                    break
                for call in tool_calls:
                    fn = call.get("function") or {}
                    name = fn.get("name", "")
                    spec = next((item for item in tool_specs if item["name"] == name), None)
                    try:
                        args = json.loads(fn.get("arguments") or "{}")
                    except (TypeError, ValueError):
                        args = {}
                    if not spec or not isinstance(args, dict):
                        output, failed = "Invalid or unavailable action.", True
                    else:
                        await io.progress(f"🔧 OpenRouter: {_describe_tool(name, args)[:180]}")
                        await io.react(_tool_reaction(name))
                        if agent.config.confirm_commands and not await io.ask_approval(
                            f"Разрешить действие OpenRouter: {name}?"
                        ):
                            output, failed = "The user denied this action.", True
                        else:
                            output, failed = await agent.toolbox.run(name, args, chat_id, io)
                    messages.append({
                        "role": "tool", "tool_call_id": call.get("id", ""),
                        "content": str(output)[:12000],
                    })
                    agent.store.save_openrouter_history(chat_id, _trim_history(messages))
            else:
                final_text = "Остановил цепочку действий: достигнут предел шагов для одного запроса."
    except asyncio.CancelledError:
        raise
    except httpx.HTTPStatusError as exc:
        failure = f"http_{exc.response.status_code}"
        log.warning("OpenRouter request failed (HTTP %s)", exc.response.status_code)
    except Exception as exc:
        failure = type(exc).__name__
        log.warning("OpenRouter request failed (%s)", type(exc).__name__)

    agent.store.save_openrouter_history(chat_id, _trim_history(messages))
    result = SimpleNamespace(
        session_id=session_id or f"openrouter-{chat_id}", is_error=bool(failure), subtype=failure or "success",
        usage=total_usage, num_turns=turns, duration_ms=round((time.monotonic() - started) * 1000),
        result=final_text, errors=[],
    )
    agent.usage.record(f"openrouter-{model}", result)
    if failure:
        return result, "⚠️ OpenRouter не ответил. Проверь доступный баланс/лимит или попробуй позже."
    return result, final_text.strip() or "Готово."
