"""One post, end to end: download, frames, screen text, speech, understanding, link checks.

Writes nothing to Notion. The other modules are imported when first needed.

Public API:
    process(post, workdir, media=None) -> Result
    process_caption(post, caption, uploader="") -> Result

CLI:
    python -m scrollsaver.pipeline <instagram url | video/image files...> [--json out.json] [--keep]
"""
import argparse
import importlib
import json
import logging
import shutil
import sys
import uuid
from dataclasses import asdict
from pathlib import Path

from . import config, keys
from .models import Evidence, Media, Post, Result

log = logging.getLogger(__name__)


def _module(name: str):
    return importlib.import_module(f"{__package__}.{name}")


def process(post: Post, workdir: Path, media: Media | None = None) -> Result:
    """Run the full pipeline. DownloadError, QuotaExhausted and ModelUnavailable propagate."""
    download = _module("download")
    frames_mod = _module("frames")
    ocr = _module("ocr")
    transcribe = _module("transcribe")
    understand = _module("understand")
    verify = _module("verify")

    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    warnings: list[str] = []

    if media is None:
        media = download.fetch(post, workdir)  # raises DownloadError

    frame_list = []
    if media.video:
        frame_list += frames_mod.extract(media.video, workdir / "frames")
    if media.images:
        frame_list += frames_mod.from_images(media.images)

    try:
        ocr.read(frame_list)
    except Exception as e:  # noqa: BLE001 - OCR is optional, keep going
        log.warning("OCR failed: %s", config.redact(e))
        warnings.append("Screen text could not be read for some frames.")

    transcript = ""
    if media.video:
        try:
            transcript = transcribe.transcribe(media.video, workdir)
        except Exception as e:  # noqa: BLE001 - transcript is optional, keep going
            log.warning("transcription failed: %s", config.redact(e))
            warnings.append("No speech transcript (transcription failed).")

    ev = Evidence(
        caption=media.caption,
        uploader=media.uploader,
        transcript=transcript,
        screen_text=ocr.condense(frame_list),
        images=list(frames_mod.key_frames(frame_list)),
    )
    items, skip_reason, model, model_warnings = understand.extract(ev)
    warnings += list(model_warnings)
    items = [verify.verify(item, ev) for item in items]
    return Result(post=post, items=items, uploader=media.uploader or "", skip_reason=skip_reason,
                  warnings=warnings, model=model)


def process_caption(post: Post, caption: str, uploader: str = "") -> Result:
    """Understand and verify from text only (caption). Used for failed downloads and the backlog pass."""
    understand = _module("understand")
    verify = _module("verify")
    ev = Evidence(caption=caption or "", uploader=uploader or "")
    items, skip_reason, model, model_warnings = understand.extract(ev)
    items = [verify.verify(item, ev) for item in items]
    warnings = list(model_warnings) + ["Caption only: the video or images were not read."]
    return Result(post=post, items=items, uploader=uploader or "", skip_reason=skip_reason,
                  warnings=warnings, model=model)


def _cli() -> int:
    parser = argparse.ArgumentParser(description="Run the Scroll Saver pipeline on one post. Writes nothing to Notion.")
    parser.add_argument("inputs", nargs="+", help="an Instagram link, or video / image files")
    parser.add_argument("--json", dest="json_out", help="also write the result as JSON to this file")
    parser.add_argument("--keep", action="store_true", help="keep the downloaded media")
    args = parser.parse_args()
    if hasattr(sys.stdout, "reconfigure"):   # a Windows console may be cp1252; item names can hold emoji
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    config.setup_logging(console=sys.stderr is not None)
    workdir = config.WORK_DIR / f"cli-{uuid.uuid4().hex[:8]}"
    try:
        if all(Path(p).exists() for p in args.inputs):
            download = _module("download")
            post = Post(id=f"upload-{uuid.uuid4().hex[:8]}", url="", kind="upload")
            media = download.from_files([Path(p) for p in args.inputs], workdir)
            result = process(post, workdir, media=media)
        else:
            post = keys.instagram_post(args.inputs[0])
            if post is None or len(args.inputs) != 1:
                print("Give one Instagram reel or post link, or video / image files.", file=sys.stderr)
                return 2
            result = process(post, workdir)
        for item in result.items:
            print(f"- {item.name} | {item.type} | {item.status} | {item.link or 'no link'}")
            if item.install:
                print(f"    install: {item.install}")
        if result.skip_reason:
            print(f"Skipped: {result.skip_reason}")
        for w in result.warnings:
            print(f"Warning: {w}")
        if args.json_out:
            Path(args.json_out).write_text(json.dumps(asdict(result), ensure_ascii=False, indent=2, default=str),
                                           encoding="utf-8")
        return 0
    finally:
        if not args.keep:
            shutil.rmtree(workdir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(_cli())
