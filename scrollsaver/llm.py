"""Model calls with a fallback chain.

Order: each Gemini model, then each OpenRouter vision model, then FreeLLMAPI (text only).
503/500/404/400/timeouts/connection errors move on at once. 429 is remembered and the chain goes on.
"""
import base64
import json
import logging
import re
import time
from pathlib import Path

import requests

from . import config
from .models import ModelUnavailable, QuotaExhausted

log = logging.getLogger(__name__)

MAX_IMAGE_BYTES = 13 * 1024 * 1024    # raw bytes; base64 adds one third, so the request stays under 18 MB
DEFAULT_RETRY_AFTER = 3600
GENERATE_DEADLINE = 360      # seconds for the whole chain of one generate_json call (about 6 minutes)
TEXT_ONLY = " (text only)"
REST_SECONDS = 900           # a busy or timed-out model is tried last for this long
_resting: dict[str, float] = {}   # "provider model" -> monotonic time until which it is tried last
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
_MIME = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp", ".gif": "image/gif"}


class _Skip(Exception):
    """This model cannot answer now: go to the next one."""


class _Limited(Exception):
    """This model is out of quota (HTTP 429)."""

    def __init__(self, delay: float | None):
        super().__init__("quota")
        self.delay = delay  # seconds the provider asked us to wait, or None if it said nothing


class _Invalid(ValueError):
    """The answer was empty, blocked or not JSON."""


def generate_json(prompt: str, images=(), *, system: str = "") -> tuple[dict, str]:
    """Ask the model chain for a JSON object. Returns (object, model name).

    A model name ending in TEXT_ONLY means the images were not read.
    The whole chain shares one deadline (GENERATE_DEADLINE). A model that times out is not retried.
    Raises QuotaExhausted when some model was out of quota and none answered, else ModelUnavailable.
    """
    pics = _fit_images(_load_images(images))
    limited = []
    deadline = time.monotonic() + GENERATE_DEADLINE
    vision = ([("gemini", m) for m in config.GEMINI_MODELS]
              + [("openrouter", m) for m in config.OPENROUTER_VISION_MODELS])
    now = time.monotonic()
    vision.sort(key=lambda a: _resting.get(f"{a[0]} {a[1]}", 0) > now)   # stable: resting ones move back
    attempts = vision + [("freellmapi", "auto")]
    for provider, model in attempts:
        if time.monotonic() >= deadline:
            log.warning("model chain stopped at the %ss deadline", GENERATE_DEADLINE)
            break
        try:
            obj = _ask(provider, model, prompt, pics, system, deadline)
        except _Limited as exc:
            limited.append(exc.delay)
            continue
        except _Skip:
            continue
        if provider == "freellmapi":
            name = f"freellmapi/auto{TEXT_ONLY}"
        else:
            name = model + (TEXT_ONLY if images and not pics else "")  # every image was dropped or unreadable
        return obj, name
    if limited:
        given = [d for d in limited if d is not None]
        raise QuotaExhausted("free quota used up", retry_after=max(given) if given else DEFAULT_RETRY_AFTER)
    raise ModelUnavailable("no model answered")


def parse_json(text: str) -> dict:
    """Return the first JSON object in text (code fences and leading prose are fine).

    A top-level list of objects becomes {"items": [...]}. Raises _Invalid when nothing usable is found.
    """
    decoder = json.JSONDecoder()
    for match in re.finditer(r"[\[{]", text or ""):
        try:
            obj, _ = decoder.raw_decode(text, match.start())
        except (ValueError, RecursionError):
            continue
        if isinstance(obj, dict):
            return obj
        if isinstance(obj, list) and all(isinstance(x, dict) for x in obj):
            return {"items": obj}
    raise _Invalid("no JSON object in the answer")


def _ask(provider: str, model: str, prompt: str, pics, system: str, deadline: float) -> dict:
    """One model: one call, and one more call if the answer is empty or not JSON."""
    for attempt in (1, 2):
        try:
            if provider == "gemini":
                text = _gemini(model, prompt, pics, system, deadline)
            elif provider == "openrouter":
                text = _openrouter(model, prompt, pics, system, deadline)
            else:
                text = _freellm(prompt, system, deadline)
            return parse_json(text)
        except _Invalid:
            log.warning("%s %s: unusable answer (attempt %d)", provider, model, attempt)
    raise _Skip()


def _gemini(model: str, prompt: str, pics, system: str, deadline: float) -> str:
    key = config.secret("GEMINI_API_KEY")
    if not key:
        raise _Skip()
    parts = [{"text": prompt}]
    for mime, data in pics:
        parts.append({"inline_data": {"mime_type": mime, "data": base64.b64encode(data).decode("ascii")}})
    body = {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2},
    }
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}
    label = f"gemini {model}"
    resp = _post(label, GEMINI_URL.format(model=model),
                 {"x-goog-api-key": key, "Content-Type": "application/json"}, body, deadline)
    _check_status(label, resp)
    data = _json(resp)
    if not isinstance(data, dict):
        raise _Invalid("not an object")
    feedback = data.get("promptFeedback")
    if isinstance(feedback, dict) and feedback.get("blockReason"):
        raise _Invalid("blocked")
    cands = data.get("candidates")
    if not isinstance(cands, list) or not cands or not isinstance(cands[0], dict):
        raise _Invalid("no candidate")
    cand = cands[0]
    if cand.get("finishReason") in ("SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT"):
        raise _Invalid("blocked")
    content = cand.get("content")
    parts = content.get("parts") if isinstance(content, dict) else None
    text = "".join(p["text"] for p in (parts or []) if isinstance(p, dict) and isinstance(p.get("text"), str))
    if not text.strip():
        raise _Invalid("empty")
    return text


def _openrouter(model: str, prompt: str, pics, system: str, deadline: float) -> str:
    key = config.secret("OPENROUTER_API_KEY")
    if not key:
        raise _Skip()
    content = [{"type": "text", "text": prompt}]
    for mime, data in pics:
        b64 = base64.b64encode(data).decode("ascii")
        content.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": content})
    label = f"openrouter {model}"
    resp = _post(label, OPENROUTER_URL,
                 {"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                 {"model": model, "messages": messages, "temperature": 0.2}, deadline)
    return _chat_text(label, resp)


def _freellm(prompt: str, system: str, deadline: float) -> str:
    """FreeLLMAPI, text only. The images are never sent here."""
    key = config.secret("FREELLMAPI_API_KEY")
    if not key:
        raise _Skip()
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    resp = _post("freellmapi", config.FREELLMAPI_URL,
                 {"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                 {"model": "auto", "messages": messages, "temperature": 0.2}, deadline)
    return _chat_text("freellmapi", resp)


def _chat_text(label: str, resp) -> str:
    """Check an OpenAI-style response and return its answer text."""
    _check_status(label, resp)
    data = _json(resp)
    if not isinstance(data, dict):
        raise _Invalid("not an object")
    error = data.get("error")
    if error:
        code = error.get("code") if isinstance(error, dict) else None
        if str(code) == "429":
            raise _Limited(_delay(None, data))
        log.warning("%s: error in a 200 answer", label)
        raise _Skip()
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise _Invalid("no choices")
    message = choices[0].get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, list):
        content = "".join(p["text"] for p in content if isinstance(p, dict) and isinstance(p.get("text"), str))
    if not isinstance(content, str) or not content.strip():
        raise _Invalid("empty")
    return content


def _post(label: str, url: str, headers: dict, body: dict, deadline: float):
    """One HTTP call. Its timeout is capped by the time left before the chain's deadline."""
    left = deadline - time.monotonic()
    if left <= 0:
        log.warning("%s: skipped, the chain deadline has passed", label)
        raise _Skip()
    try:
        return requests.post(url, headers=headers, json=body, timeout=min(config.LLM_TIMEOUT, left))
    except requests.RequestException as exc:
        # Log the exception type only: its text can hold URLs or other values.
        log.warning("%s: request failed (%s)", label, type(exc).__name__)
        _resting[label] = time.monotonic() + REST_SECONDS
        raise _Skip() from None


def _check_status(label: str, resp) -> None:
    code = resp.status_code
    if code == 200:
        return
    if code == 429:
        log.warning("%s: quota (HTTP 429)", label)
        raise _Limited(_delay(resp, _json(resp)))
    log.warning("%s: HTTP %s", label, code)
    if code >= 500:
        _resting[label] = time.monotonic() + REST_SECONDS
    raise _Skip()


def _json(resp):
    try:
        return resp.json()
    except ValueError:
        return None


def _delay(resp, body) -> float | None:
    """Largest retry delay the answer mentions (Retry-After header or retryDelay "37s"), or None."""
    seen = []
    if resp is not None:
        try:
            seen.append(float(resp.headers.get("Retry-After", "")))
        except (TypeError, ValueError):
            pass
    seen.extend(_retry_delays(body))
    return max(seen) if seen else None


def _retry_delays(obj) -> list[float]:
    found = []
    if isinstance(obj, dict):
        for key, value in obj.items():
            if key == "retryDelay" and isinstance(value, str):
                match = re.match(r"\s*(\d+(?:\.\d+)?)", value)
                if match:
                    found.append(float(match.group(1)))
            else:
                found.extend(_retry_delays(value))
    elif isinstance(obj, list):
        for value in obj:
            found.extend(_retry_delays(value))
    return found


def _load_images(paths) -> list[tuple[str, bytes]]:
    pics = []
    for path in paths:
        path = Path(path)
        try:
            data = path.read_bytes()
        except OSError:
            log.warning("image unreadable: %s", path.name)
            continue
        pics.append((_MIME.get(path.suffix.lower(), "image/jpeg"), data))
    return pics


def _fit_images(pics):
    """Keep the images under MAX_IMAGE_BYTES by dropping them evenly, in order."""
    total = sum(len(data) for _, data in pics)
    if total <= MAX_IMAGE_BYTES:
        return pics
    n = len(pics)
    for k in range(n - 1, -1, -1):
        picked = [pics[(i * n) // k] for i in range(k)] if k else []
        if sum(len(data) for _, data in picked) <= MAX_IMAGE_BYTES:
            log.warning("dropped %d of %d images to fit the request size", n - k, n)
            return picked
    return []
