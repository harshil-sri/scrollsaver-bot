"""Fetch Instagram posts without a login and read shared links."""
import json
import logging
import re
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

import requests

from . import config, keys
from .models import DownloadError, Media, Post

log = logging.getLogger(__name__)

VIDEO_EXT = {".mp4", ".mov", ".webm", ".mkv"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp"}
_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_THROTTLE_WORDS = ("rate limit", "rate-limit", "try again later", "timed out", "timeout",
                   "connection", "network", "temporarily")
_THROTTLE_CODE = re.compile(r"\b429\b")   # whole word only: a shortcode such as "AB429x" must not count


def _is_share(url: str) -> bool:
    parts = urlsplit(url)
    return parts.netloc.lower().removeprefix("www.") == "instagram.com" and parts.path.startswith("/share/")


def resolve_share(url: str) -> str:
    """Follow an instagram.com/share/ redirect with a plain GET (no login). Return the input on failure."""
    try:
        resp = requests.get(url, allow_redirects=True, timeout=15, headers=_HEADERS, stream=True)
        final = resp.url
        resp.close()
    except requests.RequestException:
        return url
    return final if keys.instagram_post(final) else url


def parse_links(text: str) -> list[Post]:
    """Instagram posts in a message, de-duplicated by id, in order of appearance."""
    posts: list[Post] = []
    seen: set[str] = set()
    for raw in keys.find_urls(text):
        url = resolve_share(raw) if _is_share(raw) else raw
        post = keys.instagram_post(url)
        if post is None or post.id in seen:
            continue
        seen.add(post.id)
        posts.append(post)
    return posts


def _run(cmd: list[str], timeout: int) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=timeout, creationflags=_NO_WINDOW, check=False)
    except subprocess.TimeoutExpired as exc:
        raise DownloadError("download timed out", retryable=True) from exc


def _retryable(stderr: str) -> bool:
    lower = (stderr or "").lower()
    return _THROTTLE_CODE.search(lower) is not None or any(word in lower for word in _THROTTLE_WORDS)


def _has_video(path: Path) -> bool:
    proc = _run(["ffprobe", "-v", "error", "-select_streams", "v", "-show_entries", "stream=codec_type",
                 "-of", "csv=p=0", str(path)], timeout=60)
    return proc.returncode == 0 and "video" in proc.stdout


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _fetch_ytdlp(post: Post, workdir: Path) -> Media:
    cmd = [sys.executable, "-m", "yt_dlp", "--ignore-config", "--quiet", "--no-progress",
           "-f", "mp4/bestvideo*+bestaudio/best", "--merge-output-format", "mp4",
           "--write-info-json", "-o", str(workdir / "%(autonumber)03d.%(ext)s")]
    if post.kind == "post":
        # Photo slides have no video format; without a login their picture is the entry's thumbnail.
        cmd += ["--ignore-no-formats-error", "--ignore-errors", "--write-thumbnail"]
    cmd += ["--", post.url]
    proc = _run(cmd, timeout=600)
    # A photo slide makes yt-dlp exit with an error even when every picture arrived.
    got_slides = post.kind == "post" and any(p.suffix.lower() in IMAGE_EXT | VIDEO_EXT for p in workdir.glob("*"))
    if proc.returncode != 0 and not got_slides:
        raise DownloadError(f"yt-dlp failed: {config.redact(proc.stderr.strip()[-300:])}",
                            retryable=_retryable(proc.stderr))
    infos = sorted(workdir.glob("*.info.json"))
    info = _read_json(infos[0]) if infos else {}
    caption = str(info.get("description") or "")
    uploader = str(info.get("uploader") or info.get("channel") or "")
    videos = [p for p in sorted(workdir.glob("*")) if p.suffix.lower() in VIDEO_EXT]
    video_stems = {p.stem for p in videos}   # a video's own thumbnail is not a slide
    images = [p for p in sorted(workdir.glob("*")) if p.suffix.lower() in IMAGE_EXT and p.stem not in video_stems]
    video = next((p for p in videos if _has_video(p)), None)
    if video is None and not images:
        raise DownloadError("no video stream in download", retryable=False, caption=caption)
    return Media(video=video, images=images, caption=caption, uploader=uploader)


def _fetch_gallery(post: Post, workdir: Path) -> Media | None:
    """Photo posts and carousels (images and videos). None when nothing was found, DownloadError when throttled."""
    outdir = workdir / "gallery"
    outdir.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, "-m", "gallery_dl", "--config-ignore", "--write-metadata",
           "-d", str(outdir), "--", post.url]
    proc = _run(cmd, timeout=600)
    files = sorted(p for p in outdir.rglob("*") if p.is_file())
    images = [p for p in files if p.suffix.lower() in IMAGE_EXT]
    videos = [p for p in files if p.suffix.lower() in VIDEO_EXT]
    if not images and not videos:
        if proc.returncode != 0 and _retryable(proc.stderr):
            raise DownloadError("gallery-dl throttled", retryable=True)
        return None
    caption, uploader = "", ""
    for meta in (p for p in files if p.suffix.lower() == ".json"):
        data = _read_json(meta)
        caption = caption or str(data.get("description") or "")
        uploader = uploader or str(data.get("username") or data.get("owner_username") or "")
    video = next((p for p in videos if _has_video(p)), None)
    if video is None and not images:   # only audio files: let yt-dlp try
        return None
    return Media(video=video, images=images, caption=caption, uploader=uploader)


def fetch(post: Post, workdir: Path) -> Media:
    """Full video as mp4, or the slides of a photo post or carousel. gallery-dl is the fallback."""
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    steps = [_fetch_ytdlp, _fetch_gallery]
    failures: list[DownloadError] = []
    for step in steps:
        try:
            media = step(post, workdir)
        except DownloadError as exc:
            if exc.retryable:
                raise
            failures.append(exc)
            continue
        if media is not None:
            return media
    if failures:
        first = failures[0]
        caption = next((f.caption for f in failures if f.caption), "")
        raise DownloadError(str(first), retryable=False, caption=caption)
    raise DownloadError("nothing downloadable in this post", retryable=False)


def from_files(paths, workdir: Path, caption: str = "") -> Media:
    """Files sent to the bot (video or screenshots). Copies them into workdir under safe names."""
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    videos: list[Path] = []
    images: list[Path] = []
    for i, raw in enumerate(paths):
        src = Path(raw)
        suffix = src.suffix.lower()
        if suffix not in VIDEO_EXT and suffix not in IMAGE_EXT:
            continue
        dst = workdir / f"upload{i:03d}{suffix}"
        shutil.copy2(src, dst)
        (videos if suffix in VIDEO_EXT else images).append(dst)
    video = next((p for p in videos if _has_video(p)), None)
    if video is None and not images:
        raise DownloadError("no usable video or image in the upload", retryable=False, caption=caption)
    return Media(video=video, images=images, caption=caption, uploader="")
