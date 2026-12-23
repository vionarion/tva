"""Incoming voice notes, files and plain text."""

import asyncio
import base64
import logging
import re
import tempfile
from datetime import datetime
from pathlib import Path

from pypdf import PdfReader
from telegram import Message, Update
from telegram.constants import ChatAction
from telegram.error import NetworkError
from telegram.ext import ContextTypes

log = logging.getLogger(__name__)

MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024  # Telegram bot API download limit
IMAGE_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}
MAX_INLINE_IMAGE_BYTES = 5 * 1024 * 1024  # larger images are only saved to disk
MAX_INLINE_PDF_BYTES = 20 * 1024 * 1024
PDF_MIN_CHARS_PER_PAGE = 200  # below this a PDF counts as a scan and goes in as page images
PDF_MAX_TEXT_CHARS = 120_000  # longer text is cut; the rest stays readable from the saved file
ALBUM_WAIT = 2.0  # seconds to collect the photos of one album into a single request


def _pdf_text(path: Path) -> str | None:
    """Text layer of a PDF, or None for scans and unreadable files (those go in as page images)."""
    try:
        pages = PdfReader(path).pages
        texts = [(p.extract_text() or "").strip() for p in pages]
    except Exception as e:
        log.info("No PDF text from %s: %s", path.name, e)
        return None
    total = sum(len(t) for t in texts)
    if not pages or total < PDF_MIN_CHARS_PER_PAGE * len(pages):
        return None
    text = "\n\n".join(f"--- page {i} ---\n{t}" for i, t in enumerate(texts, 1))
    if len(text) > PDF_MAX_TEXT_CHARS:
        text = text[:PDF_MAX_TEXT_CHARS] + "\n[... text cut, read the rest from the file]"
    return f"[Text of {path.name}, {len(pages)} pages]\n{text}"


class MediaMixin:
    async def on_voice(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._allowed(update):
            await update.message.reply_text(f"Not authorized. Your Telegram user id is {update.effective_user.id}.")
            return
        msg = update.message
        media = msg.voice or msg.audio or msg.video_note
        chat_id = self._cid(update)
        await context.bot.send_chat_action(chat_id, ChatAction.TYPING)

        with tempfile.TemporaryDirectory() as tmp:
            # Groq picks the format from the file extension; Telegram voice notes are Ogg Opus.
            mime = getattr(media, "mime_type", None)
            suffix = ".mp4" if msg.video_note else {
                "audio/mpeg": ".mp3", "audio/mp4": ".m4a", "audio/x-m4a": ".m4a",
                "audio/wav": ".wav", "audio/x-wav": ".wav", "audio/flac": ".flac",
            }.get(mime, ".ogg")
            path = Path(tmp) / f"audio{suffix}"
            # Big forwarded recordings sometimes break mid-download; retry before giving up.
            for attempt in range(3):
                try:
                    tg_file = await media.get_file()
                    await tg_file.download_to_drive(path)
                    break
                except NetworkError:
                    if attempt == 2:
                        log.warning("audio download failed 3 times", exc_info=True)
                        await msg.reply_text("⚠️ Не смог скачать аудио из Telegram (обрыв связи). Пришли ещё раз.")
                        return
                    await asyncio.sleep(3 * (attempt + 1))
            text = await self.transcriber.transcribe(path)

        if not text:
            await msg.reply_text("🤷 I couldn't hear anything in that audio.")
            return
        if msg.caption:
            text = f"{msg.caption}\n{text}"
        await self.run_turn(chat_id, text, voice=True, message=msg)

    async def on_file(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._allowed(update):
            await update.message.reply_text(f"Not authorized. Your Telegram user id is {update.effective_user.id}.")
            return
        msg = update.message
        if msg.media_group_id:
            # An album arrives as separate messages; collect them into one request.
            batch = self.albums.setdefault(msg.media_group_id, [])
            batch.append(msg)
            if len(batch) > 1:
                return
            await asyncio.sleep(ALBUM_WAIT)
            messages = self.albums.pop(msg.media_group_id)
        else:
            messages = [msg]

        attachments, notes = [], []
        for m in messages:
            try:
                block, note = await self._save_incoming(m)
            except ValueError as e:
                await m.reply_text(f"⚠️ {e}")
                continue
            notes.append(note)
            if block:
                attachments.append(block)
        if not notes:
            return
        caption = "\n".join(m.caption for m in messages if m.caption)
        text = (caption + "\n" if caption else "") + "\n".join(notes)
        await self.run_turn(
            self._cid(update), text, voice=False, attachments=attachments, message=messages[0]
        )

    async def _save_incoming(self, msg: Message) -> tuple[dict | None, str]:
        """Download a photo/document into workspace/inbox; return (content block, note for the agent)."""
        if msg.photo:
            media, name, mime = msg.photo[-1], f"photo_{msg.message_id}.jpg", "image/jpeg"
        else:
            media = msg.document
            name = msg.document.file_name or f"file_{msg.message_id}"
            mime = msg.document.mime_type or "application/octet-stream"
        if (media.file_size or 0) > MAX_DOWNLOAD_BYTES:
            raise ValueError(f"{name} is over Telegram's 20 MB bot download limit.")

        inbox = self.config.workspace_dir / "inbox"
        inbox.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r"[^\w.\-]+", "_", Path(name).name)
        path = inbox / f"{datetime.now(self.config.tz):%Y%m%d-%H%M%S}_{safe}"
        await (await media.get_file()).download_to_drive(path)
        size = path.stat().st_size
        note = f"[The user sent a file, saved at {path} ({mime}, {size} bytes)]"

        if mime == "application/pdf":
            text = await asyncio.to_thread(_pdf_text, path)
            if text:
                note += (
                    "\n[PDF text layer only, pages are not attached; to see layout, charts or images,"
                    " Read the file with the pages parameter]"
                )
                return {"type": "text", "text": text}, note

        data = None
        if (mime in IMAGE_TYPES and size <= MAX_INLINE_IMAGE_BYTES) or (
            mime == "application/pdf" and size <= MAX_INLINE_PDF_BYTES
        ):
            data = base64.standard_b64encode(path.read_bytes()).decode()
        if data and mime in IMAGE_TYPES:
            return {
                "type": "image",
                "source": {"type": "base64", "media_type": mime, "data": data, "path": str(path)},
            }, note
        if data:
            return {"type": "document", "source": {"type": "base64", "media_type": mime, "data": data}}, note
        return None, note

    async def on_text(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._allowed(update):
            await update.message.reply_text(f"Not authorized. Your Telegram user id is {update.effective_user.id}.")
            return
        await self.run_turn(self._cid(update), update.message.text, voice=False, message=update.message)
