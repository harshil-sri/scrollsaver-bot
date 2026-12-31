import subprocess
from pathlib import Path

import pytest

from scrollsaver import keys, download
from scrollsaver.models import DownloadError, Media, Post


def test_parse_links_dedupes_by_id_and_skips_non_posts(monkeypatch):
    monkeypatch.setattr(download, "resolve_share", lambda url: url)
    text = ("see https://www.instagram.com/reel/AbC_1-x/?igsh=1 and https://instagram.com/reel/AbC_1-x "
            "plus https://www.instagram.com/p/Q1/ and https://www.instagram.com/someone/ and https://a.dev/x")
    posts = download.parse_links(text)
    assert [(p.id, p.kind) for p in posts] == [("AbC_1-x", "reel"), ("Q1", "post")]


def test_parse_links_resolves_share_links(monkeypatch):
    seen = []

    def fake_resolve(url):
        seen.append(url)
        return "https://www.instagram.com/reel/SHARE01/"

    monkeypatch.setattr(download, "resolve_share", fake_resolve)
    posts = download.parse_links("https://www.instagram.com/share/XYZ/")
    assert seen == ["https://www.instagram.com/share/XYZ/"]
    assert [p.id for p in posts] == ["SHARE01"]


def test_resolve_share_returns_input_when_request_fails(monkeypatch):
    import requests

    def boom(*args, **kwargs):
        raise requests.ConnectionError("offline")

    monkeypatch.setattr(download.requests, "get", boom)
    assert download.resolve_share("https://www.instagram.com/share/XYZ/") == "https://www.instagram.com/share/XYZ/"


@pytest.mark.parametrize("stderr, retryable", [
    ("ERROR: HTTP Error 429: Too Many Requests", True),
    ("ERROR: Connection reset by peer", True),
    ("ERROR: This content isn't available, try again later", True),
    ("ERROR: Private account", False),
    ("ERROR: Video unavailable. This post has been removed", False),
    ("", False),
])
def test_retryable_classification(stderr, retryable):
    assert download._retryable(stderr) is retryable


def test_from_files_keeps_safe_names_and_skips_other_types(tmp_path, monkeypatch):
    monkeypatch.setattr(download, "_has_video", lambda p: p.suffix == ".mp4")
    src = tmp_path / "src"
    src.mkdir()
    clip = src / "my clip (1).MP4"
    clip.write_bytes(b"x")
    shot = src / "shot.png"
    shot.write_bytes(b"y")
    evil = src / "notes.exe"
    evil.write_bytes(b"z")
    media = download.from_files([clip, shot, evil], tmp_path / "work", caption="hello")
    assert media.video.name == "upload000.mp4"
    assert [p.name for p in media.images] == ["upload001.png"]
    assert media.caption == "hello"
    assert not any(p.name.startswith("upload002") for p in (tmp_path / "work").iterdir())


def test_from_files_without_usable_media_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(download, "_has_video", lambda p: False)
    src = tmp_path / "a.mp4"
    src.write_bytes(b"x")
    with pytest.raises(DownloadError) as info:
        download.from_files([src], tmp_path / "work", caption="cap")
    assert info.value.retryable is False and info.value.caption == "cap"


def test_fetch_uses_ytdlp_result(tmp_path, monkeypatch):
    post = Post(id="A1", url="https://www.instagram.com/reel/A1/")
    media = Media(caption="c", uploader="u")
    monkeypatch.setattr(download, "_fetch_ytdlp", lambda p, w: media)
    assert download.fetch(post, tmp_path / "w") is media


def test_fetch_falls_back_to_gallery_for_photo_posts(tmp_path, monkeypatch):
    post = Post(id="R1", url="https://www.instagram.com/reel/R1/", kind="reel")

    def ytdlp_no_video(p, w):
        raise DownloadError("no video", retryable=False)

    monkeypatch.setattr(download, "_fetch_ytdlp", ytdlp_no_video)
    gallery = Media(images=[tmp_path / "1.jpg"])
    monkeypatch.setattr(download, "_fetch_gallery", lambda p, w: gallery)
    assert download.fetch(post, tmp_path / "w") is gallery


def test_photo_slides_are_kept_even_when_yt_dlp_reports_an_error(monkeypatch, tmp_path):
    def fake_run(cmd, timeout):
        assert "--ignore-no-formats-error" in cmd and "--write-thumbnail" in cmd
        work = tmp_path / "w"
        for name in ("001.mp4", "001.jpg", "002.jpg", "003.jpg"):
            (work / name).write_bytes(b"x")
        (work / "000.info.json").write_text('{"description": "cap", "uploader": "u"}', encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 1, "", "ERROR: No video formats found!")

    monkeypatch.setattr(download, "_run", fake_run)
    monkeypatch.setattr(download, "_has_video", lambda p: True)
    media = download.fetch(keys.instagram_post("https://www.instagram.com/p/C1/"), tmp_path / "w")
    assert media.video.name == "001.mp4"
    assert [p.name for p in media.images] == ["002.jpg", "003.jpg"]
    assert media.caption == "cap"


def test_gallery_throttling_is_retryable(tmp_path, monkeypatch):
    post = Post(id="P9", url="https://www.instagram.com/p/P9/", kind="post")
    monkeypatch.setattr(download, "_run", lambda cmd, timeout: type(
        "P", (), {"returncode": 1, "stdout": "", "stderr": "HTTP Error 429: Too Many Requests"})())
    with pytest.raises(DownloadError) as info:
        download._fetch_gallery(post, tmp_path / "w")
    assert info.value.retryable is True


def test_fetch_raises_when_nothing_is_found(tmp_path, monkeypatch):
    post = Post(id="A2", url="https://www.instagram.com/reel/A2/")

    def ytdlp_fail(p, w):
        raise DownloadError("removed", retryable=False)

    monkeypatch.setattr(download, "_fetch_ytdlp", ytdlp_fail)
    monkeypatch.setattr(download, "_fetch_gallery", lambda p, w: None)
    with pytest.raises(DownloadError) as info:
        download.fetch(post, tmp_path / "w")
    assert info.value.retryable is False


def test_fetch_does_not_try_gallery_when_throttled(tmp_path, monkeypatch):
    post = Post(id="A3", url="https://www.instagram.com/reel/A3/")

    def ytdlp_throttled(p, w):
        raise DownloadError("429", retryable=True)

    def gallery_must_not_run(p, w):
        raise AssertionError("gallery-dl should not run while throttled")

    monkeypatch.setattr(download, "_fetch_ytdlp", ytdlp_throttled)
    monkeypatch.setattr(download, "_fetch_gallery", gallery_must_not_run)
    with pytest.raises(DownloadError) as info:
        download.fetch(post, tmp_path / "w")
    assert info.value.retryable is True


def test_429_counts_only_as_a_whole_word():
    # Regression: any "429" substring was a throttle, so a shortcode like "AB429x" in the stderr made a
    # removed post retryable.
    assert download._retryable("ERROR: [Instagram] AB429xyz: Requested content is not available") is False
    assert download._retryable("ERROR: HTTP Error 429: Too Many Requests") is True


def test_gallery_with_only_audio_files_falls_through_to_ytdlp(tmp_path, monkeypatch):
    # Regression: gallery-dl output with only an audio-only mp4 returned Media(video=None, images=[]),
    # so the post ended with nothing and yt-dlp never ran.
    post = Post(id="AU1", url="https://www.instagram.com/reel/AU1/", kind="reel")

    def fake_run(cmd, timeout):
        outdir = Path(cmd[cmd.index("-d") + 1])
        (outdir / "audio_only.mp4").write_bytes(b"not really")
        return type("P", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(download, "_run", fake_run)
    monkeypatch.setattr(download, "_has_video", lambda path: False)
    sentinel = Media(video=tmp_path / "w" / "001.mp4", images=[], caption="c", uploader="u")
    monkeypatch.setattr(download, "_fetch_ytdlp", lambda p, w: sentinel)
    assert download.fetch(post, tmp_path / "w") is sentinel
