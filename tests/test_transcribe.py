import pytest

from scrollsaver import transcribe
from scrollsaver.models import QuotaExhausted


def test_keep_drops_noise_hallucinations_and_empty_segments():
    good = {"text": " Remotion is a video framework. ", "no_speech_prob": 0.01, "avg_logprob": -0.3,
            "compression_ratio": 1.4}
    assert transcribe._keep(good) is True
    assert transcribe._keep({**good, "no_speech_prob": 0.9}) is False
    assert transcribe._keep({**good, "avg_logprob": -1.8}) is False
    assert transcribe._keep({**good, "compression_ratio": 3.0}) is False
    assert transcribe._keep({**good, "text": "Thank you."}) is False
    assert transcribe._keep({**good, "text": "Thanks for watching!"}) is False
    assert transcribe._keep({**good, "text": "   "}) is False


class _Resp:
    def __init__(self, status, body=None, headers=None):
        self.status_code = status
        self._body = body or {}
        self.headers = headers or {}

    def json(self):
        return self._body


def _fake_audio_run(cmd, timeout):
    # The ffprobe check says there is audio; the ffmpeg call writes a small file at the end of argv.
    if cmd[0] == "ffprobe":
        return type("P", (), {"returncode": 0, "stdout": "audio\n"})()
    with open(cmd[-1], "wb") as fh:
        fh.write(b"ID3fake")
    return type("P", (), {"returncode": 0, "stdout": "", "stderr": ""})()


def test_transcribe_joins_kept_segments(tmp_path, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-key-value-123")
    monkeypatch.setattr(transcribe, "_run", _fake_audio_run)
    body = {"segments": [
        {"text": "Remotion and FFmpeg", "no_speech_prob": 0.0, "avg_logprob": -0.2, "compression_ratio": 1.1},
        {"text": "Thanks for watching", "no_speech_prob": 0.0, "avg_logprob": -0.2, "compression_ratio": 1.1},
        {"text": "music noise", "no_speech_prob": 0.95, "avg_logprob": -0.2, "compression_ratio": 1.1},
    ]}
    monkeypatch.setattr(transcribe.requests, "post", lambda *a, **k: _Resp(200, body))
    video = tmp_path / "v.mp4"
    video.write_bytes(b"x")
    assert transcribe.transcribe(video, tmp_path / "w") == "Remotion and FFmpeg"


def test_transcribe_raises_quota_exhausted_on_429(tmp_path, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-key-value-123")
    monkeypatch.setattr(transcribe, "_run", _fake_audio_run)
    monkeypatch.setattr(transcribe.requests, "post", lambda *a, **k: _Resp(429, headers={"retry-after": "120"}))
    video = tmp_path / "v.mp4"
    video.write_bytes(b"x")
    with pytest.raises(QuotaExhausted) as info:
        transcribe.transcribe(video, tmp_path / "w")
    assert info.value.retry_after == 120.0


def test_transcribe_without_audio_returns_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(transcribe, "_run", lambda cmd, timeout: type("P", (), {"returncode": 0, "stdout": ""})())

    def must_not_post(*a, **k):
        raise AssertionError("no audio, so no request")

    monkeypatch.setattr(transcribe.requests, "post", must_not_post)
    video = tmp_path / "v.mp4"
    video.write_bytes(b"x")
    assert transcribe.transcribe(video, tmp_path / "w") == ""


def test_transcribe_non_json_200_raises_runtime_error(tmp_path, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-key-value-123")
    monkeypatch.setattr(transcribe, "_run", _fake_audio_run)

    class NotJson(_Resp):
        def json(self):
            raise ValueError("no json")

    monkeypatch.setattr(transcribe.requests, "post", lambda *a, **k: NotJson(200))
    video = tmp_path / "v.mp4"
    video.write_bytes(b"x")
    with pytest.raises(RuntimeError):
        transcribe.transcribe(video, tmp_path / "w")


def test_transcribe_ffmpeg_timeout_raises_runtime_error(tmp_path, monkeypatch):
    import subprocess

    def slow(cmd, timeout):
        if cmd[0] == "ffprobe":
            return type("P", (), {"returncode": 0, "stdout": "audio\n"})()
        raise subprocess.TimeoutExpired(cmd, timeout)

    monkeypatch.setenv("GROQ_API_KEY", "test-key-value-123")
    monkeypatch.setattr(transcribe.subprocess, "run", lambda cmd, **k: slow(cmd, k["timeout"]))
    video = tmp_path / "v.mp4"
    video.write_bytes(b"x")
    with pytest.raises(RuntimeError):
        transcribe.transcribe(video, tmp_path / "w")


def test_transcribe_without_key_raises_runtime_error(tmp_path, monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.setattr(transcribe, "_run", _fake_audio_run)
    video = tmp_path / "v.mp4"
    video.write_bytes(b"x")
    with pytest.raises(RuntimeError):
        transcribe.transcribe(video, tmp_path / "w")


def test_keep_drops_thank_you_for_watching_and_symbol_only_segments():
    # Regression: "Thank you for watching." was kept (the regex only knew "thanksforwatching"),
    # and a segment of music symbols only was kept because its normalised key was empty.
    good = {"text": "Remotion is a video framework.", "no_speech_prob": 0.01, "avg_logprob": -0.3,
            "compression_ratio": 1.4}
    assert transcribe._keep({**good, "text": "Thank you for watching."}) is False
    assert transcribe._keep({**good, "text": "♪ ♪"}) is False
    assert transcribe._keep({**good, "text": "♪ Remotion is a video framework ♪"}) is True
