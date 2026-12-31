import shutil
import subprocess

import numpy as np
import pytest
from PIL import Image

from scrollsaver import config, frames
from scrollsaver.models import Frame

needs_ffmpeg = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")),
                                  reason="ffmpeg is not installed")


def _png(path, colour, size=(64, 48)):
    Image.new("RGB", size, colour).save(path)
    return path


def _make_video(path, source):
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", source,
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)], check=True, timeout=120)
    return path


def test_from_images_uses_index_as_time(tmp_path):
    items = frames.from_images([tmp_path / "a.jpg", tmp_path / "b.jpg"])
    assert [f.time for f in items] == [0.0, 1.0]
    assert items[1].path.name == "b.jpg"


def test_identical_images_have_zero_hash_distance(tmp_path):
    a = _png(tmp_path / "a.png", (10, 200, 30))
    b = _png(tmp_path / "b.png", (10, 200, 30))
    assert (frames._dhash(a) != frames._dhash(b)).sum() == 0


def test_key_frames_respects_limit_order_and_coverage(tmp_path):
    items = []
    for i in range(30):
        path = _png(tmp_path / f"f{i:02d}.png", (i * 8, 100, 255 - i * 8))
        items.append(Frame(path=path, time=float(i), text=f"word{i} shared"))
    outs = frames.key_frames(items, limit=5)
    assert len(outs) == 5
    assert all(p.exists() and p.suffix == ".jpg" for p in outs)
    names = [p.name for p in outs]
    assert names == sorted(names)   # rank order is time order
    with Image.open(outs[0]) as img:
        assert max(img.size) <= config.IMAGE_LONG_EDGE


def test_key_frames_prefers_frames_with_new_words(tmp_path):
    texts = ["hello world", "hello world", "hello world", "NEW TITLE here", "hello world", "hello world"]
    items = [Frame(path=_png(tmp_path / f"g{i}.png", (i * 30, 0, 0)), time=float(i), text=t)
             for i, t in enumerate(texts)]
    outs = frames.key_frames(items, limit=2)
    assert [p.name for p in outs] == ["key_00.jpg", "key_01.jpg"]
    # The second slice must pick frame 3 (the one with new words), which is the red-ish one (90, 0, 0).
    with Image.open(outs[1]) as img:
        red, _green, _blue = img.convert("RGB").getpixel((5, 5))
    assert abs(red - 90) < 12


@needs_ffmpeg
def test_static_screen_collapses_to_one_frame(tmp_path):
    video = _make_video(tmp_path / "still.mp4", "color=c=red:s=160x120:d=6:r=10")
    kept = frames.extract(video, tmp_path / "out")
    assert len(kept) == 1
    assert kept[0].time == 0.0


@needs_ffmpeg
def test_short_popup_is_caught_by_scene_change(tmp_path):
    source = ("color=c=red:s=160x120:d=5:r=30,"
              "drawbox=x=20:y=20:w=100:h=60:color=white:t=fill:enable='between(t,2.1,2.4)'")
    video = _make_video(tmp_path / "popup.mp4", source)
    kept = frames.extract(video, tmp_path / "out")
    assert any(2.1 <= f.time <= 2.45 for f in kept)


@needs_ffmpeg
def test_short_popups_at_the_same_spot_all_get_a_frame(tmp_path):
    # Regression: 12 titles, each 0.4 s, same place, over a moving background. Before the fix only 3 of 12
    # windows got a frame (the scene score of a small text swap is below SCENE_THRESHOLD, and the timed
    # sample was 2 s).
    from PIL import ImageDraw, ImageFont

    fps, lead, pop = 25, 2.0, 0.4
    titles = [f"Title {i:02d}" for i in range(12)]
    shots = tmp_path / "shots"
    shots.mkdir()
    font = ImageFont.load_default(size=40)
    total = lead + pop * len(titles) + lead
    yy, xx = np.mgrid[0:240, 0:320]
    for f in range(int(total * fps)):
        t = f / fps
        base = 127 + 90 * np.sin((xx + 25 * t) / 37.0) * np.cos((yy - 15 * t) / 29.0)
        rgb = np.stack([base, 255 - base, 0.5 * base + 60], axis=-1).clip(0, 255).astype("uint8")
        img = Image.fromarray(rgb)
        idx = int((t - lead) // pop)
        if 0 <= t - lead < pop * len(titles):
            draw = ImageDraw.Draw(img)
            draw.rectangle([20, 60, 300, 130], fill=(255, 255, 255))
            draw.text((30, 70), titles[idx], font=font, fill=(10, 10, 10))
        img.save(shots / f"f_{f:05d}.png")
    video = tmp_path / "popups.mp4"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-framerate", str(fps),
                    "-i", str(shots / "f_%05d.png"), "-c:v", "libx264", "-pix_fmt", "yuv420p", str(video)],
                   check=True, timeout=120)
    kept = frames.extract(video, tmp_path / "out")
    times = [f.time for f in kept]
    for i in range(len(titles)):
        start = lead + i * pop
        assert any(start <= t < start + pop for t in times), f"no frame for title {i}"


def test_thin_keeps_the_frames_that_differ_from_their_neighbours():
    # 30 frames that look alike, with three distinct pop-up frames at 7, 14 and 21.
    base = np.zeros(256, dtype=bool)
    hashes = [base.copy() for _ in range(30)]
    for k, i in enumerate((7, 14, 21)):
        hashes[i] = np.zeros(256, dtype=bool)
        hashes[i][k * 80:(k + 1) * 80] = True
    # Down to 9 frames, only zero-distance frames are removed: the three pop-ups must all survive.
    kept = frames._thin(hashes, limit=9)
    assert len(kept) == 9
    assert kept[0] == 0 and kept[-1] == 29
    assert {7, 14, 21} <= set(kept)


def test_thin_returns_everything_under_the_limit():
    hashes = [np.zeros(256, dtype=bool) for _ in range(5)]
    assert frames._thin(hashes, limit=10) == [0, 1, 2, 3, 4]


@needs_ffmpeg
def test_changing_screen_gives_sorted_frames_with_timestamps(tmp_path):
    video = _make_video(tmp_path / "moving.mp4", "testsrc=s=160x120:d=5:r=10")
    kept = frames.extract(video, tmp_path / "out")
    assert len(kept) > 1
    times = [f.time for f in kept]
    assert times == sorted(times)
    assert 0.0 <= times[0] and times[-1] <= 5.5
    assert all(f.path.exists() for f in kept)
    assert len(kept) <= config.MAX_FRAMES
