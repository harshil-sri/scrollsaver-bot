"""Pick the frames worth reading: scene changes, a slow timed sample, and near-duplicate removal."""
import logging
import re
import subprocess
from pathlib import Path

import numpy as np
from PIL import Image

from . import config
from .models import Frame

log = logging.getLogger(__name__)

SCENE_THRESHOLD = 0.10   # ffmpeg scene score that counts as a change (low, so short pop-ups are caught)
SAMPLE_SECONDS = 0.25    # timed sample: shorter than the shortest pop-up we must catch (0.4 s), so none falls between samples
HASH_DISTANCE = 4        # dHash bits that may differ between two "same" frames (of 256)
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _run(cmd: list[str], timeout: int) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=timeout, creationflags=_NO_WINDOW, check=False)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{cmd[0]} timed out") from None


def _duration(video: Path) -> float:
    proc = _run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(video)],
                timeout=60)
    try:
        return float(proc.stdout.strip())
    except ValueError:
        return float(config.MAX_VIDEO_SECONDS)


def _has_video(video: Path) -> bool:
    proc = _run(["ffprobe", "-v", "error", "-select_streams", "v", "-show_entries", "stream=codec_type",
                 "-of", "csv=p=0", str(video)], timeout=60)
    return proc.returncode == 0 and "video" in proc.stdout


def _dhash(path: Path) -> np.ndarray:
    """Difference hash on a 17x16 grey thumbnail: 256 bits, robust to noise, sensitive to text changes."""
    with Image.open(path) as img:
        small = np.asarray(img.convert("L").resize((17, 16), Image.BILINEAR), dtype=np.int16)
    return (small[:, 1:] > small[:, :-1]).flatten()


def extract(video: Path, outdir: Path) -> list[Frame]:
    """Frames at screen changes plus a timed sample, near-duplicates dropped, sorted by time."""
    video, outdir = Path(video), Path(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    for stale in outdir.glob("raw_*.jpg"):   # leftovers from an earlier run would break the timestamps
        stale.unlink()
    if not _has_video(video):
        return []
    # Frame 0 (isnan), any scene change, and one frame at least every SAMPLE_SECONDS (frame-rate independent).
    # showinfo prints one line per selected frame, in output order, with its timestamp.
    select = (f"gt(scene\\,{SCENE_THRESHOLD})+isnan(prev_selected_t)"
              f"+gte(t-prev_selected_t\\,{SAMPLE_SECONDS})")
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-y", "-i", str(video),
           "-t", str(config.MAX_VIDEO_SECONDS), "-vf", f"select='{select}',showinfo",
           "-fps_mode", "vfr", "-q:v", "3", str(outdir / "raw_%05d.jpg")]
    proc = _run(cmd, timeout=900)
    raw = sorted(outdir.glob("raw_*.jpg"))
    if proc.returncode != 0 and not raw:
        raise RuntimeError(f"ffmpeg frame extraction failed (code {proc.returncode})")
    stamps = [float(t) for t in re.findall(r"pts_time:([0-9.]+)", proc.stderr)]
    if len(stamps) != len(raw):
        log.warning("frame timestamps do not match frame count; using the sampling interval")
        stamps = [i * SAMPLE_SECONDS for i in range(len(raw))]

    # The very last frame (the end of the clip, or of the part that is kept).
    end = min(_duration(video), float(config.MAX_VIDEO_SECONDS)) - 0.2
    if end > 0:
        last = outdir / "raw_99999.jpg"
        _run(["ffmpeg", "-hide_banner", "-nostdin", "-y", "-ss", f"{end:.2f}", "-i", str(video),
              "-frames:v", "1", "-q:v", "3", str(last)], timeout=300)
        if last.exists():
            raw.append(last)
            stamps.append(end)

    kept: list[Frame] = []
    hashes: list[np.ndarray] = []
    for path, when in zip(raw, stamps):
        digest = _dhash(path)
        if any(np.count_nonzero(digest != old) <= HASH_DISTANCE for old in hashes):
            path.unlink(missing_ok=True)
            continue
        hashes.append(digest)
        kept.append(Frame(path=path, time=when))

    if len(kept) > config.MAX_FRAMES:
        chosen = set(_thin(hashes, config.MAX_FRAMES))
        for i, frame in enumerate(kept):
            if i not in chosen:
                frame.path.unlink(missing_ok=True)
        kept = [kept[i] for i in sorted(chosen)]
    return kept


def _thin(hashes: list[np.ndarray], limit: int) -> list[int]:
    """Indexes of at most `limit` frames. Repeatedly drops the interior frame closest to one of its
    neighbours, so a pop-up that differs from both neighbours survives the cap. Ends are kept."""
    limit = max(limit, 2)
    order = list(range(len(hashes)))
    if len(order) <= limit:
        return order
    gaps = [int(np.count_nonzero(hashes[a] != hashes[b])) for a, b in zip(order, order[1:])]
    while len(order) > limit:
        best = min(range(1, len(order) - 1), key=lambda k: min(gaps[k - 1], gaps[k]))
        left, right = order[best - 1], order[best + 1]
        gaps[best - 1:best + 1] = [int(np.count_nonzero(hashes[left] != hashes[right]))]
        del order[best]
    return order


def from_images(images) -> list[Frame]:
    """Photo posts and screenshots: the 'time' is the image index."""
    return [Frame(path=Path(p), time=float(i)) for i, p in enumerate(images)]


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]{3,}", (text or "").lower()))


def key_frames(frames: list[Frame], limit: int = config.MAX_KEY_FRAMES) -> list[Path]:
    """Frames the model sees: one per time slice, preferring the frame that adds the most new words."""
    ordered = sorted(frames, key=lambda f: f.time)
    if not ordered:
        return []
    # Novelty: how many words this frame shows that no earlier frame showed.
    seen: set[str] = set()
    novelty: list[int] = []
    for frame in ordered:
        words = _words(frame.text)
        novelty.append(len(words - seen))
        seen |= words
    n = len(ordered)
    if n <= limit:
        chosen = list(range(n))
    else:
        edges = [round(k * n / limit) for k in range(limit + 1)]
        chosen = []
        for a, b in zip(edges, edges[1:]):
            if a < b:
                chosen.append(max(range(a, b), key=lambda i: (novelty[i], -i)))
    paths: list[Path] = []
    for rank, i in enumerate(chosen):
        src = ordered[i].path
        dst = src.with_name(f"key_{rank:02d}.jpg")
        with Image.open(src) as img:
            img = img.convert("RGB")
            img.thumbnail((config.IMAGE_LONG_EDGE, config.IMAGE_LONG_EDGE))
            img.save(dst, "JPEG", quality=85)
        paths.append(dst)
    return paths
