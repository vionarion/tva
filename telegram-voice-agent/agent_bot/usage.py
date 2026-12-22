"""Usage log (data/usage.jsonl) for all providers and the Claude subscription's rate-limit status.

On a Claude subscription nothing is billed per token: turns count against the plan's
5-hour and weekly limits. Claude Code reports those limits as they change; the latest
status is kept in data/rate_limits.json and shown by /usage. The limits only concern the
Claude provider: callers consult limited() only when Claude runs the turn.
"""

import json
import time
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

import httpx

LIMIT_NAMES = {
    "five_hour": "5-hour limit",
    "seven_day": "weekly limit",
    "seven_day_opus": "weekly Opus limit",
    "seven_day_sonnet": "weekly Sonnet limit",
    "overage": "extra usage",
}


class LimitReached(Exception):
    pass


class UsageTracker:
    def __init__(self, data_dir: Path, tz):
        self.path = data_dir / "usage.jsonl"
        self.limits_path = data_dir / "rate_limits.json"
        self.tz = tz
        self._daily: defaultdict[str, dict] = defaultdict(lambda: {"turns": 0, "steps": 0, "in": 0, "out": 0})
        if self.path.exists():
            for line in self.path.read_text(encoding="utf-8").splitlines():
                try:
                    self._add(json.loads(line))
                except (ValueError, KeyError):
                    continue
        try:
            self._limits: dict[str, dict] = json.loads(self.limits_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            self._limits = {}

    def _today(self) -> str:
        return datetime.now(self.tz).date().isoformat()

    def _add(self, rec: dict) -> None:
        if "turns" not in rec:
            return  # per-call record from the earlier API-billed version
        day = self._daily[rec["date"]]
        day["turns"] += rec["turns"]
        day["steps"] += rec["steps"]
        day["in"] += rec["in"]
        day["out"] += rec["out"]

    def record(self, model: str, result) -> None:
        """Log one finished turn (a claude_agent_sdk ResultMessage or a provider result of the same shape)."""
        usage = result.usage or {}
        rec = {
            "ts": datetime.now(self.tz).isoformat(timespec="seconds"),
            "date": self._today(),
            "model": model,
            "turns": 1,
            "steps": result.num_turns,
            "in": usage.get("input_tokens", 0)
            + usage.get("cache_read_input_tokens", 0)
            + usage.get("cache_creation_input_tokens", 0),
            "out": usage.get("output_tokens", 0),
            "seconds": round(result.duration_ms / 1000, 1),
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")
        self._add(rec)

    def record_limit(self, info) -> None:
        """Store a claude_agent_sdk RateLimitInfo update."""
        self._limits[info.rate_limit_type or "five_hour"] = {
            "status": info.status,
            "resets_at": info.resets_at,
            "utilization": info.utilization,
        }
        self.limits_path.parent.mkdir(parents=True, exist_ok=True)
        self.limits_path.write_text(json.dumps(self._limits), encoding="utf-8")

    def clear_limits(self) -> None:
        self._limits = {}
        self.limits_path.unlink(missing_ok=True)

    def _rejected(self) -> list[tuple[str, dict]]:
        now = time.time()
        return [
            (kind, lim) for kind, lim in self._limits.items()
            if lim["status"] == "rejected" and (lim.get("resets_at") or 0) > now
        ]

    def _reset_time(self, ts: int | None) -> str:
        if not ts:
            return "unknown"
        return datetime.fromtimestamp(ts, self.tz).strftime("%a %H:%M")

    def limited(self) -> bool:
        """A Claude subscription limit is known to be exhausted (meaningless for other providers)."""
        return bool(self._rejected())

    def resets_at(self) -> int | None:
        """When the last exhausted limit resets (unix time), if any is exhausted."""
        return max((lim.get("resets_at") or 0 for _, lim in self._rejected()), default=None)

    def limit_message(self) -> str:
        return "; ".join(
            f"Subscription {LIMIT_NAMES.get(kind, kind)} reached, resets {self._reset_time(lim.get('resets_at'))}"
            for kind, lim in self._rejected()
        )

    def check_limit(self) -> None:
        """Refuse new turns while a subscription limit is known to be exhausted."""
        if self.limited():
            raise LimitReached(self.limit_message() + ". I'll be back then.")

    def summary(self, claude: bool = False) -> str:
        """Usage for today, 7 and 30 days; with claude=True also the Claude subscription limits."""
        today = datetime.now(self.tz).date()

        def total(days: int) -> dict:
            out = {"turns": 0, "steps": 0, "in": 0, "out": 0}
            for i in range(days):
                d = self._daily.get((today - timedelta(days=i)).isoformat())
                if d:
                    for k in out:
                        out[k] += d[k]
            return out

        lines = []
        for label, days in (("Today", 1), ("Last 7 days", 7), ("Last 30 days", 30)):
            t = total(days)
            lines.append(
                f"{label}: {t['turns']} requests · {t['steps']} steps · "
                f"{t['in'] / 1000:.0f}k in / {t['out'] / 1000:.0f}k out tokens"
            )
        if not claude:
            return "\n".join(lines) + "\n(counted locally; the provider's plan limits apply)"
        if self._limits:
            lines.append("")
            for kind, lim in self._limits.items():
                used = f"{lim['utilization'] * 100:.0f}% used, " if lim.get("utilization") is not None else ""
                lines.append(
                    f"{LIMIT_NAMES.get(kind, kind)}: {lim['status']} ({used}resets {self._reset_time(lim.get('resets_at'))})"
                )
        return "\n".join(lines) + "\n(Claude subscription: usage counts against plan limits, not billed per token)"

    async def live_limits(self, oauth_token: str | None) -> str | None:
        """Exact plan usage in plain Russian, read from the rate-limit headers of a 1-token Haiku request.

        The SDK's rate-limit events carry only the status (utilization stays empty), so /usage asks
        the API directly; the request itself costs next to nothing."""
        if not oauth_token:
            return None
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                r = await client.post(
                    "https://api.anthropic.com/v1/messages",
                    headers={
                        "Authorization": f"Bearer {oauth_token}",
                        "anthropic-beta": "oauth-2025-04-20",
                        "anthropic-version": "2023-06-01",
                    },
                    json={
                        "model": "claude-haiku-5-5",
                        "max_tokens": 1,
                        "system": "You are Claude Code, Anthropic's official CLI for Claude.",
                        "messages": [{"role": "user", "content": "hi"}],
                    },
                )
            h = r.headers
            if "anthropic-ratelimit-unified-5h-utilization" not in h:
                return None
        except Exception:
            return None

        now = time.time()
        lines, worst = [], 0.0
        for key, name, window in (("5h", "5-часовой лимит", 5 * 3600), ("7d", "Недельный лимит", 7 * 86400)):
            used = float(h.get(f"anthropic-ratelimit-unified-{key}-utilization") or 0)
            reset = int(float(h.get(f"anthropic-ratelimit-unified-{key}-reset") or 0))
            worst = max(worst, used)
            bar = "▓" * round(used * 10) + "░" * (10 - round(used * 10))
            when = datetime.fromtimestamp(reset, self.tz)
            day = "сегодня" if when.date() == datetime.now(self.tz).date() else when.strftime("%d.%m")
            lines.append(f"{name}: {bar} {used * 100:.0f}%")
            # pace: share of the limit used vs share of the window already passed
            passed = min(max(1 - (reset - now) / window, 0.01), 1)
            if h.get(f"anthropic-ratelimit-unified-{key}-status") == "rejected" or used >= 1:
                pace = "исчерпан"
            elif used > passed + 0.1:
                pace = f"тратим быстрее нормы (прошло {passed * 100:.0f}% срока)"
            else:
                pace = f"в норме (прошло {passed * 100:.0f}% срока)"
            lines.append(f"  сброс {day} в {when:%H:%M}, {pace}")
        if worst >= 1:
            verdict = "⛔ Упёрлись в лимит"
        elif worst >= 0.8:
            verdict = "⚠️ Близко к лимиту — лучше без тяжёлых задач до сброса"
        elif worst >= 0.5:
            verdict = "🟡 Запас есть, но тратим заметно"
        else:
            verdict = "✅ Запаса много"
        return verdict + "\n" + "\n".join(lines)

    def summary_ru(self) -> str:
        today = datetime.now(self.tz).date()
        lines = []
        for label, days in (("Сегодня", 1), ("За 7 дней", 7)):
            turns = steps = 0
            for i in range(days):
                d = self._daily.get((today - timedelta(days=i)).isoformat())
                if d:
                    turns += d["turns"]
                    steps += d["steps"]
            lines.append(f"{label}: {turns} запросов, {steps} шагов")
        return "\n".join(lines)

    async def openrouter_summary(self, api_key: str | None) -> str | None:
        """Spending on the OpenRouter backup key, or None if it's not set or the lookup fails."""
        if not api_key:
            return None
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                r = await client.get(
                    "https://openrouter.ai/api/v1/key", headers={"Authorization": f"Bearer {api_key}"}
                )
                r.raise_for_status()
                data = r.json()["data"]
            usage, limit = data.get("usage") or 0, data.get("limit")
            if limit is None:
                return f"Резервная модель: потрачено ${usage:.2f}"
            return f"Резервная модель: потрачено ${usage:.2f} из ${limit:.2f}"
        except Exception:
            return None
