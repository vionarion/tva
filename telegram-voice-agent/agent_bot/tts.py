"""Text-to-speech: local Piper voices, encoded as OGG/Opus so Telegram shows a voice message."""

import asyncio
import io
import logging
import re
import wave
from pathlib import Path

import av

log = logging.getLogger(__name__)

VOICES = {"en": "en_US-lessac-medium", "ru": "ru_RU-irina-medium"}
MAX_SPOKEN_CHARS = 2200
MIN_SPOKEN_CHARS = 3


def speakable(text: str) -> str:
    """Plain prose for the voice: no code, links, tables or markup; capped in length."""
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    text = re.sub(r"`[^`]*`", " ", text)
    text = re.sub(r"https?://\S+", " ", text)
    text = re.sub(r"^\s*\|.*\|\s*$", " ", text, flags=re.M)
    text = re.sub(r"^\s*[-*•]\s+", "", text, flags=re.M)
    text = re.sub(r"[*_#>~]+", "", text)
    text = re.sub(r"[^\w\s.,;:!?()%$€£₽/'\"-]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > MAX_SPOKEN_CHARS:
        cut = text[:MAX_SPOKEN_CHARS]
        end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
        text = cut[: end + 1] if end > MAX_SPOKEN_CHARS // 2 else cut
    return text


def pick_language(text: str) -> str:
    cyrillic = len(re.findall(r"[а-яёА-ЯЁ]", text))
    latin = len(re.findall(r"[a-zA-Z]", text))
    return "ru" if cyrillic > latin else "en"


class Speaker:
    def __init__(self, voices_dir: Path):
        self.voices_dir = voices_dir
        self._voices: dict = {}
        # One CPU core: synthesize one reply at a time, and only load a voice when first needed.
        self._lock = asyncio.Lock()

    def _voice(self, lang: str):
        if lang not in self._voices:
            from piper import PiperVoice

            self._voices[lang] = PiperVoice.load(str(self.voices_dir / f"{VOICES[lang]}.onnx"))
        return self._voices[lang]

    def _render(self, text: str, lang: str) -> bytes:
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wav:
            self._voice(lang).synthesize_wav(text, wav)
        buf.seek(0)
        out = io.BytesIO()
        with av.open(buf) as src, av.open(out, "w", format="ogg") as dst:
            stream = dst.add_stream("libopus", rate=48000, layout="mono")
            resampler = av.AudioResampler(format="s16", layout="mono", rate=48000)
            for frame in src.decode(audio=0):
                for piece in resampler.resample(frame):
                    dst.mux(stream.encode(piece))
            dst.mux(stream.encode(None))
        return out.getvalue()

    async def synthesize(self, text: str) -> bytes | None:
        """OGG/Opus bytes for the text, or None when there is nothing worth saying or synthesis fails."""
        spoken = speakable(text)
        if len(spoken) < MIN_SPOKEN_CHARS:
            return None
        lang = pick_language(spoken)
        async with self._lock:
            try:
                return await asyncio.to_thread(self._render, spoken, lang)
            except Exception as e:
                log.warning("Voice synthesis failed: %s", e)
                return None
