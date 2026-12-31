"""On-screen text with RapidOCR (local, no API quota) and a condensed text for the model."""
import logging
import re
from difflib import SequenceMatcher

from .models import Frame

log = logging.getLogger(__name__)

_engine = None
_RECENT = 500   # near-duplicate check compares against this many recent lines (keeps it fast)


def _get_engine():
    global _engine
    if _engine is None:
        from rapidocr_onnxruntime import RapidOCR
        # 6 threads beat the default on this 16-thread PC and leave room for the rest of the job.
        _engine = RapidOCR(intra_op_num_threads=6)
    return _engine


def read(frames: list[Frame]) -> list[Frame]:
    """Set .text on every frame. A frame that fails keeps an empty text."""
    engine = _get_engine()
    for frame in frames:
        try:
            result, _elapsed = engine(str(frame.path))
            frame.text = "\n".join(str(item[1]) for item in (result or []))
        except Exception as exc:  # one bad frame must not stop the job
            log.warning("OCR failed on one frame (%s)", type(exc).__name__)
            frame.text = ""
    return frames


def _clean(line: str) -> str:
    return re.sub(r"\s+", " ", line).strip()


def _norm(line: str) -> str:
    # Keep letters of every script (names in Japanese, Arabic, Cyrillic...), drop only spacing and punctuation.
    return re.sub(r"[\W_]", "", line.casefold())


def _short(key: str) -> bool:
    """Too short to be a name or title. Two CJK characters can be a whole name, two ASCII letters cannot."""
    return len(key) < 2 or (len(key) < 3 and key.isascii())


def _stamp(seconds: float) -> str:
    whole = int(seconds)
    return f"[{whole // 60}:{whole % 60:02d}]"


def _name_score(line: str) -> int:
    """Rough score for lines that look like names, titles, handles or addresses."""
    score = 0
    if any(re.search(r"[A-Z][a-z]+[A-Z]|[A-Z]{2,}|^[A-Z]", word) for word in line.split()):
        score += 2
    if re.search(r"[./@]|\.[a-z]{2,}", line):
        score += 1
    if len(line) <= 40:
        score += 1
    return score


def _priority_order(lines: list[tuple[float, str]], slices: int = 10) -> list[int]:
    """Line indexes, best first: by name score, then round-robin across time slices so that
    equal scores do not always go to the start of the video."""
    scores = [_name_score(text) for _, text in lines]
    times = [t for t, _ in lines]
    lo, hi = min(times), max(times)
    span = (hi - lo) or 1.0
    slot = [min(slices - 1, int((t - lo) / span * slices)) for t in times]
    order: list[int] = []
    for score in sorted(set(scores), reverse=True):
        groups = [[i for i in range(len(lines)) if scores[i] == score and slot[i] == s]
                  for s in range(slices)]
        while any(groups):
            for group in groups:
                if group:
                    order.append(group.pop(0))
    return order


def _similar(a: str, b: str) -> bool:
    # "10 best cafes" and "11 best cafes" differ only by digits: a different line, not OCR jitter.
    digits_a, digits_b = re.sub(r"\D", "", a), re.sub(r"\D", "", b)
    if digits_a and digits_b and digits_a != digits_b:
        return False
    if abs(len(a) - len(b)) > 0.2 * max(len(a), len(b)):
        return False
    matcher = SequenceMatcher(None, a, b, autojunk=False)
    return matcher.quick_ratio() >= 0.85 and matcher.ratio() >= 0.85


def condense(frames: list[Frame], max_chars: int = 12000) -> str:
    """Unique lines in first-seen order with a rough timestamp. Over the limit, name-like lines win."""
    lines: list[tuple[float, str]] = []   # (time, text)
    norms: list[str] = []
    seen: set[str] = set()
    for frame in sorted(frames, key=lambda f: f.time):
        for raw in (frame.text or "").splitlines():
            line = _clean(raw)
            key = _norm(line)
            if _short(key) or key in seen:
                continue
            if any(_similar(key, old) for old in norms[-_RECENT:]):
                continue
            seen.add(key)
            norms.append(key)
            lines.append((frame.time, line))

    rendered = [f"{_stamp(t)} {text}" for t, text in lines]
    if sum(len(r) + 1 for r in rendered) <= max_chars:
        return "\n".join(rendered)

    # Over the limit: keep the most name-like lines, then restore time order.
    budget = max_chars - 60
    order = _priority_order(lines)
    keep: set[int] = set()
    used = 0
    for i in order:
        size = len(rendered[i]) + 1
        if used + size > budget:
            continue
        keep.add(i)
        used += size
    omitted = len(lines) - len(keep)
    body = "\n".join(rendered[i] for i in sorted(keep))
    return f"{body}\n[{omitted} more lines omitted]" if omitted else body
