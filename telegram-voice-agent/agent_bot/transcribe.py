"""Speech-to-text: Groq's hosted Whisper when GROQ_API_KEY is set, local faster-whisper otherwise or as a fallback."""

import asyncio
import logging
from pathlib import Path

import httpx

log = logging.getLogger(__name__)

GROQ_URL = "https://api.groq.com/openai/v1/audio/transcriptions"


class Transcriber:
    def __init__(
        self, model_size: str, language: str | None, models_dir: Path,
        groq_api_key: str | None = None, groq_model: str = "whisper-large-v3-turbo",
    ):
        self.model_size = model_size
        self.models_dir = models_dir
        self.language = language
        self.groq_api_key = groq_api_key
        self.groq_model = groq_model
        self.model = None
        # Whisper isn't safe to call from several threads at once; serialize transcriptions.
        self._lock = asyncio.Lock()
        if not groq_api_key:
            self._load()

    def _load(self):
        # Imported here so the ~800 MB model stays out of memory while Groq does the work.
        from faster_whisper import WhisperModel

        log.info("Loading Whisper model '%s' (first start downloads it)...", self.model_size)
        # int8 keeps CPU RAM low (~1 GB for 'small'); device='auto' uses a GPU if present.
        self.model = WhisperModel(
            self.model_size, device="auto", compute_type="int8", download_root=str(self.models_dir)
        )
        log.info("Whisper model ready.")

    def _run_local(self, path: Path) -> str:
        if self.model is None:
            self._load()
        segments, info = self.model.transcribe(
            str(path), language=self.language, beam_size=5, vad_filter=True
        )
        text = " ".join(s.text.strip() for s in segments).strip()
        log.info("Transcribed %.1fs of audio locally (lang=%s)", info.duration, info.language)
        return text

    async def _run_groq(self, path: Path) -> str:
        data = {"model": self.groq_model, "response_format": "json", "temperature": "0"}
        if self.language:
            data["language"] = self.language
        async with httpx.AsyncClient(timeout=60) as client:
            r = await client.post(
                GROQ_URL,
                headers={"Authorization": f"Bearer {self.groq_api_key}"},
                data=data,
                files={"file": (path.name, path.read_bytes())},
            )
        r.raise_for_status()
        text = r.json().get("text", "").strip()
        log.info("Transcribed %d bytes of audio with Groq", path.stat().st_size)
        return text

    def set_language(self, language: str | None) -> None:
        """Update the transcription language (e.g., 'en', 'ru', or None for auto-detect)."""
        self.language = language

    async def transcribe(self, path: Path) -> str:
        if self.groq_api_key:
            try:
                return await self._run_groq(path)
            except Exception as e:
                # The message names only the status/URL, never the key.
                log.warning("Groq transcription failed, using the local model: %s", e)
        async with self._lock:
            return await asyncio.to_thread(self._run_local, path)
