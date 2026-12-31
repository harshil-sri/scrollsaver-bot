"""Speech to text with Groq Whisper (free tier). Drops segments that are probably not speech."""
import logging
import re
import subprocess
from pathlib import Path

import requests

from . import config
from .models import QuotaExhausted

log = logging.getLogger(__name__)

GROQ_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
MAX_AUDIO_BYTES = 24 * 1024 * 1024   # Groq limit is 25 MB
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
# Whisper's usual inventions over music or silence, compared after removing punctuation and spaces.
_HALLUCINATION = re.compile(r"^(thankyou|thankyouforwatching|thanksforwatching|music|you|bye|subtitlesby.*|amaraorg.*)$")


def _run(cmd: list[str], timeout: int) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=timeout, creationflags=_NO_WINDOW, check=False)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{cmd[0]} timed out") from None


def _has_audio(video: Path) -> bool:
    proc = _run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=codec_type",
                 "-of", "csv=p=0", str(video)], timeout=60)
    return proc.returncode == 0 and "audio" in proc.stdout


def _is_hallucination(text: str) -> bool:
    key = re.sub(r"[\W_]", "", text.lower())
    return bool(key) and _HALLUCINATION.match(key) is not None


def _keep(segment: dict) -> bool:
    """False for segments that are probably music, noise or a known hallucination."""
    if float(segment.get("no_speech_prob") or 0) > 0.6:
        return False
    if float(segment.get("avg_logprob") or 0) < -1.0:
        return False
    if float(segment.get("compression_ratio") or 0) > 2.4:
        return False
    text = str(segment.get("text") or "").strip()
    # Symbols only (for example "♪ ♪") are music, not speech.
    return bool(re.sub(r"[\W_]", "", text)) and not _is_hallucination(text)


def _retry_after(headers) -> float:
    try:
        return float(headers.get("retry-after") or 3600)
    except (TypeError, ValueError):
        return 3600.0


def transcribe(video: Path, workdir: Path) -> str:
    """Transcript text, or "" when the video has no audio. Raises QuotaExhausted on HTTP 429."""
    video, workdir = Path(video), Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    if not _has_audio(video):
        return ""
    api_key = config.secret("GROQ_API_KEY")
    if not api_key:
        raise RuntimeError("GROQ_API_KEY is not set")

    audio = workdir / "speech.mp3"
    proc = _run(["ffmpeg", "-hide_banner", "-nostdin", "-y", "-i", str(video), "-vn", "-ac", "1",
                 "-ar", "16000", "-t", str(config.MAX_VIDEO_SECONDS), "-c:a", "libmp3lame", "-b:a", "48k",
                 str(audio)], timeout=600)
    if proc.returncode != 0 or not audio.exists():
        raise RuntimeError("audio extraction failed")
    if audio.stat().st_size > MAX_AUDIO_BYTES:
        raise RuntimeError("audio too large for Groq")

    with open(audio, "rb") as fh:
        try:
            resp = requests.post(
                GROQ_URL,
                headers={"Authorization": f"Bearer {api_key}"},
                files={"file": (audio.name, fh, "audio/mpeg")},
                data={"model": config.GROQ_WHISPER_MODEL, "response_format": "verbose_json",
                      "temperature": "0"},
                timeout=(10, 180),
            )
        except requests.RequestException as exc:
            raise RuntimeError(f"Groq request failed ({type(exc).__name__})") from None
    if resp.status_code == 429:
        raise QuotaExhausted("Groq free quota used up", retry_after=_retry_after(resp.headers))
    if resp.status_code != 200:
        raise RuntimeError(f"Groq HTTP {resp.status_code}")
    try:
        data = resp.json()
    except ValueError:
        raise RuntimeError("Groq returned a non-JSON response") from None
    if not isinstance(data, dict):
        raise RuntimeError("Groq returned an unexpected response")
    segments = data.get("segments") or []
    if not segments:
        text = str(data.get("text") or "").strip()
        return "" if _is_hallucination(text) else text
    return " ".join(str(s.get("text") or "").strip() for s in segments if _keep(s)).strip()
