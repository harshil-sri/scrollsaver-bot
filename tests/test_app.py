import sys
import types

import pytest

from scrollsaver import app, config
from scrollsaver.models import (NEEDS_SCREENSHOT, TODO, VERIFIED, DownloadError, Item, ModelUnavailable, Post,
                                QuotaExhausted, Result, Saved)
from scrollsaver.store import Store


class FakeNotion:
    def __init__(self, action="added"):
        self.action = action
        self.saved = []

    def save(self, items, source_url):
        self.saved.append((list(items), source_url))
        return [Saved(page_id=f"page-{i}", name=it.name, action=self.action, status=it.status, link=it.link)
                for i, it in enumerate(items, 1)]


class FakePipeline:
    def __init__(self, process=None, caption=None):
        self._process = process
        self._caption = caption
        self.calls = []

    def process(self, post, workdir, media=None):
        self.calls.append(("process", post.id, media))
        if isinstance(self._process, Exception):
            raise self._process
        if self._process is not None:
            return self._process(post)
        return Result(post=post, items=[Item(name="Tool A", type="Tool", status=VERIFIED, link="https://a.dev")])

    def process_caption(self, post, caption, uploader=""):
        self.calls.append(("caption", post.id, caption))
        return Result(post=post, items=[Item(name="From caption", type="Website", status=VERIFIED)])


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "WORK_DIR", tmp_path / "work")
    monkeypatch.setattr(config, "INTERNSHIPS_INBOX", tmp_path / "internships" / "inbox.md")
    (tmp_path / "internships").mkdir()
    return Store(tmp_path / "state.db")


def queue(store, post_id="ABC", **kw):
    store.add_job(post_id, url=f"https://www.instagram.com/reel/{post_id}/", kind="reel", chat_id=5, **kw)
    return store.next_job()


def test_success_saves_marks_processed_and_finishes(env):
    job = queue(env)
    notion = FakeNotion()
    report = app.run_job(job, env, notion=notion, pipeline=FakePipeline())
    assert [s.name for s in report.saved] == ["Tool A"]
    assert notion.saved[0][1] == "https://www.instagram.com/reel/ABC/"
    assert env.is_processed("ABC")
    assert env.get_job(job["id"])["state"] == "done"
    assert report.requeued == "" and report.failed == ""


def test_retryable_download_error_requeues_and_counts(env):
    job = queue(env)
    report = app.run_job(job, env, notion=FakeNotion(),
                         pipeline=FakePipeline(process=DownloadError("rate limit", retryable=True)))
    row = env.get_job(job["id"])
    assert row["state"] == "queued" and row["attempts"] == 1
    assert report.requeued and not env.is_processed("ABC")


def test_retries_exhausted_uses_caption_fallback(env):
    job = queue(env)
    env.requeue(job["id"], 0, count_attempt=True)
    env.requeue(job["id"], 0, count_attempt=True)  # attempts is now 2
    job = env.next_job()
    pipe = FakePipeline(process=DownloadError("rate limit", retryable=True, caption="Tool X by Y"))
    report = app.run_job(job, env, notion=FakeNotion(), pipeline=pipe)
    assert ("caption", "ABC", "Tool X by Y") in pipe.calls
    assert [s.name for s in report.saved] == ["From caption"]
    assert env.get_job(job["id"])["state"] == "done"


def test_permanent_failure_without_caption_saves_needs_screenshot(env):
    job = queue(env)
    notion = FakeNotion()
    report = app.run_job(job, env, notion=notion,
                         pipeline=FakePipeline(process=DownloadError("removed", retryable=False)))
    items = notion.saved[0][0]
    assert items[0].status == NEEDS_SCREENSHOT and items[0].name == "Instagram reel ABC"
    assert env.is_processed("ABC")
    assert report.saved[0].status == NEEDS_SCREENSHOT


def test_quota_requeues_without_counting_attempts(env):
    job = queue(env)
    report = app.run_job(job, env, notion=FakeNotion(),
                         pipeline=FakePipeline(process=QuotaExhausted(retry_after=7200)))
    row = env.get_job(job["id"])
    assert row["state"] == "queued" and row["attempts"] == 0
    assert row["not_before"] > job["created_at"] + 3000
    assert report.requeued
    assert report.hold == app.MAX_QUOTA_WAIT   # never a day-long stop


def test_model_unavailable_gives_up_after_many_tries(env):
    job = queue(env)
    env.requeue(job["id"], 0, count_attempt=True)  # attempts 1
    for _ in range(app.MAX_MODEL_ATTEMPTS - 2):
        env.requeue(env.get_job(job["id"])["id"], 0, count_attempt=True)
    job = env.next_job()
    assert job["attempts"] == app.MAX_MODEL_ATTEMPTS - 1
    report = app.run_job(job, env, notion=FakeNotion(), pipeline=FakePipeline(process=ModelUnavailable()))
    assert env.get_job(job["id"])["state"] == "failed"
    assert report.failed


def test_internship_inbox_gets_new_rows_only(env):
    item = Item(name="Summer Lab", type="Internship", status=VERIFIED, link="https://lab.example",
                domains=["Internships"], deadline="2027-01-31", summary="Apply | now *fast*\nnext")
    pipe = FakePipeline(process=lambda post: Result(post=post, items=[item]))
    job = queue(env, "I1")
    app.run_job(job, env, notion=FakeNotion(action="added"), pipeline=pipe)
    path = config.INTERNSHIPS_INBOX
    text = path.read_text(encoding="utf-8")
    assert "UNTRUSTED" in text
    assert text.count("## Summer Lab") == 1
    assert "|" not in text.split("## Summer Lab")[1].split("## ")[0]
    assert "*" not in text.split("## Summer Lab")[1].split("## ")[0]

    job = queue(env, "I2")
    app.run_job(job, env, notion=FakeNotion(action="merged"), pipeline=pipe)
    assert path.read_text(encoding="utf-8").count("## Summer Lab") == 1  # merged rows are not new


def test_internship_skipped_when_folder_missing(env, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "INTERNSHIPS_INBOX", tmp_path / "no-such-folder" / "inbox.md")
    item = Item(name="X", type="Internship", status=VERIFIED)
    job = queue(env, "I3")
    app.run_job(job, env, notion=FakeNotion(), pipeline=FakePipeline(process=lambda p: Result(post=p, items=[item])))
    assert not (tmp_path / "no-such-folder").exists()


def test_upload_files_deleted_after_success(env, tmp_path, monkeypatch):
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    picture = incoming / "1.jpg"
    picture.write_bytes(b"x")

    fake_download = types.ModuleType("scrollsaver.download")
    fake_download.from_files = lambda paths, workdir, caption="": types.SimpleNamespace(
        video=None, images=list(paths), caption=caption, uploader="")
    monkeypatch.setitem(sys.modules, "scrollsaver.download", fake_download)

    env.add_job("upload-1", kind="upload", chat_id=5, files=[picture], caption="shot")
    job = env.next_job()
    pipe = FakePipeline()
    report = app.run_job(job, env, notion=FakeNotion(), pipeline=pipe)
    assert pipe.calls[0][0] == "process" and pipe.calls[0][2] is not None
    assert not picture.exists()
    assert env.is_processed("upload-1")
    assert report.saved


def test_upload_files_kept_when_requeued(env, tmp_path, monkeypatch):
    picture = tmp_path / "2.jpg"
    picture.write_bytes(b"x")
    fake_download = types.ModuleType("scrollsaver.download")
    fake_download.from_files = lambda paths, workdir, caption="": types.SimpleNamespace(
        video=None, images=list(paths), caption=caption, uploader="")
    monkeypatch.setitem(sys.modules, "scrollsaver.download", fake_download)
    env.add_job("upload-2", kind="upload", chat_id=5, files=[picture])
    job = env.next_job()
    app.run_job(job, env, notion=FakeNotion(), pipeline=FakePipeline(process=QuotaExhausted()))
    assert picture.exists()  # the requeued job still needs it
    assert env.get_job(job["id"])["state"] == "queued"
