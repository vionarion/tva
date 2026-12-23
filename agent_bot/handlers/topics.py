"""Forum topics: one conversation per topic, encoded into a single synthetic chat id."""

from telegram.ext import ExtBot

TOPIC_MUL = 100000  # forum topics: synthetic chat key = chat * TOPIC_MUL - thread, decoded again on send
PRIVATE_TOPIC_BASE = 10**18  # private chats with topics: key = BASE + chat*MUL + thread


def topic_key(chat_id: int, thread_id: int | None) -> int:
    """One conversation per forum topic (groups and private chats with topics)."""
    if not thread_id:
        return chat_id
    if chat_id < 0:
        return chat_id * TOPIC_MUL - thread_id
    return PRIVATE_TOPIC_BASE + chat_id * TOPIC_MUL + thread_id


def split_topic_key(key: int) -> tuple[int, int | None]:
    if key >= PRIVATE_TOPIC_BASE:
        return divmod(key - PRIVATE_TOPIC_BASE, TOPIC_MUL)
    if abs(key) < 10**15:
        return key, None
    thread = (-key) % TOPIC_MUL
    return (key + thread) // TOPIC_MUL, thread


class TopicBot(ExtBot):
    """Bot that turns a topic key back into (chat, message_thread_id) for every API call."""

    async def _post(self, endpoint, data=None, **kwargs):
        if data and isinstance(data.get("chat_id"), int):
            chat, thread = split_topic_key(data["chat_id"])
            if thread:
                data = {**data, "chat_id": chat, "message_thread_id": thread}
        return await super()._post(endpoint, data, **kwargs)
