import hashlib
import re

from scrollsaver import ocr
from scrollsaver.models import Frame


def _frame(t, text, path="x.jpg"):
    return Frame(path=path, time=t, text=text)


def test_condense_keeps_first_seen_order_and_drops_repeats():
    frames = [_frame(4, "Remotion\nHyperFrames"), _frame(0, "Stop paying\nRemotion"), _frame(8, "FFmpeg")]
    text = ocr.condense(frames)
    assert text.splitlines() == ["[0:00] Stop paying", "[0:00] Remotion", "[0:04] HyperFrames", "[0:08] FFmpeg"]


def test_condense_drops_ocr_jitter_and_short_noise():
    frames = [_frame(0, "Netflix Tech Blog"), _frame(2, "Netflix Tech BIog\n--\nx"), _frame(4, "Netflix Tech Blog!")]
    lines = ocr.condense(frames).splitlines()
    assert lines == ["[0:00] Netflix Tech Blog"]


def test_condense_over_limit_keeps_name_like_lines_and_says_so():
    # Distinct random-looking lines, so none is dropped as a near-duplicate.
    filler = [_frame(float(i), "".join(hashlib.md5(f"{i}-{k}".encode()).hexdigest()[:12] for k in range(3)))
              for i in range(60)]
    names = [_frame(90.0, "Chaos Monkey"), _frame(95.0, "NetflixTechBlog.com")]
    text = ocr.condense(filler + names, max_chars=900)
    assert len(text) <= 900
    assert "Chaos Monkey" in text
    assert "NetflixTechBlog.com" in text
    assert "more lines omitted" in text
    stamps = re.findall(r"^\[(\d+):(\d{2})\] ", text, flags=re.M)
    seconds = [int(m) * 60 + int(s) for m, s in stamps]
    assert len(seconds) == len(stamps) > 2
    assert seconds == sorted(seconds)


def test_condense_over_limit_spreads_equal_lines_across_the_video():
    frames = [_frame(float(i * 3), f"Line{hashlib.md5(str(i).encode()).hexdigest()[:12]}") for i in range(200)]
    text = ocr.condense(frames, max_chars=1200)
    stamps = re.findall(r"^\[(\d+):(\d{2})\] ", text, flags=re.M)
    seconds = [int(m) * 60 + int(s) for m, s in stamps]
    assert seconds and max(seconds) >= 400   # some lines come from the last third (of 600 s)


def test_read_sets_text_and_survives_a_bad_frame(tmp_path, monkeypatch):
    class FakeEngine:
        def __call__(self, path):
            if "bad" in path:
                raise ValueError("corrupt image")
            return [[[0, 0], "Remotion", 0.9], [[0, 1], "FFmpeg", 0.8]], 0.1

    monkeypatch.setattr(ocr, "_get_engine", lambda: FakeEngine())
    good = _frame(0, "", path=str(tmp_path / "good.jpg"))
    bad = _frame(2, "", path=str(tmp_path / "bad.jpg"))
    ocr.read([good, bad])
    assert good.text == "Remotion\nFFmpeg"
    assert bad.text == ""


def test_read_handles_empty_result(tmp_path, monkeypatch):
    class Empty:
        def __call__(self, path):
            return None, 0.0

    monkeypatch.setattr(ocr, "_get_engine", lambda: Empty())
    frame = _frame(0, "old", path=str(tmp_path / "a.jpg"))
    ocr.read([frame])
    assert frame.text == ""


def test_condense_keeps_names_in_non_latin_scripts():
    # Regression: _norm used to strip everything but a-z0-9, so these names were dropped entirely.
    frames = [_frame(0, "東京タワー\nمطعم الشام\nПушкин кафе")]
    lines = ocr.condense(frames).splitlines()
    assert lines == ["[0:00] 東京タワー", "[0:00] مطعم الشام", "[0:00] Пушкин кафе"]


def test_condense_keeps_numbered_lines_that_differ_only_by_digits():
    # Regression: "10 best cafes" and "11 best cafes" were merged as OCR jitter.
    frames = [_frame(0, "10 best cafes in Paris"), _frame(3, "11 best cafes in Paris")]
    lines = ocr.condense(frames).splitlines()
    assert lines == ["[0:00] 10 best cafes in Paris", "[0:03] 11 best cafes in Paris"]


def test_condense_still_merges_jitter_when_one_side_reads_a_letter_as_a_digit():
    frames = [_frame(0, "Netflix Tech Blog"), _frame(2, "Netflix Tech B1og")]
    assert ocr.condense(frames).splitlines() == ["[0:00] Netflix Tech Blog"]
