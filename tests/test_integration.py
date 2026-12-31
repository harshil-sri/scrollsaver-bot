"""Seam test: app.run_job through the real pipeline, store and notion modules.

Faked: the network (every socket connect fails), the media download, ffmpeg frame extraction,
OCR, speech transcription and the language models. Notion is the in-memory FakeNotion from
test_notion.py, so the real duplicate rule runs. Verify's search helpers are faked as well.
"""
import socket
import time

import pytest
from PIL import Image

from scrollsaver import app, config, download, frames, llm, notion, ocr, transcribe, verify
from scrollsaver.models import CHECK, VERIFIED, Frame, Media
from scrollsaver.notion import NotionError
from scrollsaver.store import Store
from test_notion import FakeNotion

POST_ID = "C0DE123"
URL = "https://www.instagram.com/reel/C0DE123/"
CAPTION = "Set up Acme Tool from github.com/acme/tool and try Second Thing. Apply: example.org/intern"

ANSWER = {
    "claimed_count": 3,
    "skip_reason": "",
    "items": [
        {"name": "Acme Tool", "type": "Repo", "domains": ["DevOps and tools"], "summary": "Runs the thing.",
         "author": "acme", "link_hint": "github.com/acme/tool", "comment_keyword": "", "name_hidden": False,
         "deadline": ""},
        {"name": "Second Thing", "type": "Tool", "domains": ["Productivity"], "summary": "A helper.",
         "author": "", "link_hint": "", "comment_keyword": "", "name_hidden": False, "deadline": ""},
        {"name": "Summer Intern Program", "type": "Internship", "domains": ["Internships"],
         "summary": "Apply by the deadline.", "author": "", "link_hint": "example.org/intern",
         "comment_keyword": "", "name_hidden": False, "deadline": "2027-03-31"},
    ],
}


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(self, *args, **kwargs):
        raise AssertionError("the test tried to open a network connection")

    monkeypatch.setattr(socket.socket, "connect", refuse)


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "WORK_DIR", tmp_path / "work")
    monkeypatch.setattr(config, "NOTION_FILE", tmp_path / "notion.json")
    monkeypatch.setattr(config, "INTERNSHIPS_INBOX", tmp_path / "internships" / "inbox.md")
    (tmp_path / "internships").mkdir()

    fake_notion = FakeNotion(page_size=100)
    monkeypatch.setattr(notion, "_call", fake_notion.call)

    source = tmp_path / "source"
    source.mkdir()
    video = source / "video.mp4"
    video.write_bytes(b"not a real video; ffmpeg is faked")
    pictures = []
    for i in range(2):
        path = source / f"frame{i}.png"
        Image.new("RGB", (64, 64), (40 * i, 80, 120)).save(path)
        pictures.append(path)

    state = {"answer": ANSWER, "calls": 0}

    def fake_fetch(post, workdir):
        return Media(video=video, caption=CAPTION, uploader="acme_fan")

    def fake_extract(video_path, outdir):
        return [Frame(path=pictures[0], time=0.0), Frame(path=pictures[1], time=2.0)]

    def fake_read(frame_list):
        for frame in frame_list:
            frame.text = "Second Thing  v2 out now"
        return frame_list

    def fake_generate(prompt, images=(), *, system=""):
        state["calls"] += 1
        return state["answer"], "fake/model"

    monkeypatch.setattr(download, "fetch", fake_fetch)
    monkeypatch.setattr(frames, "extract", fake_extract)
    monkeypatch.setattr(ocr, "read", fake_read)
    monkeypatch.setattr(transcribe, "transcribe", lambda video_path, workdir: "")
    monkeypatch.setattr(llm, "generate_json", fake_generate)
    monkeypatch.setattr(verify, "_search", lambda kind, name, author: [])   # no web search
    monkeypatch.setattr(verify, "_readme", lambda owner, repo: "")          # no README fetch
    monkeypatch.setattr(verify, "_exists", lambda cand: True)               # no address check

    store = Store(tmp_path / "state.db")
    return {"store": store, "notion": fake_notion, "state": state, "tmp": tmp_path}


def _job(store, post_id=POST_ID):
    store.add_job(post_id, url=URL, kind="reel", chat_id=7, source="chat")
    return store.next_job()


def test_reel_is_saved_with_verified_link_and_check_for_the_rest(env):
    store, fake = env["store"], env["notion"]
    report = app.run_job(_job(store), store)

    assert report.failed == "" and report.requeued == ""
    assert report.model == "fake/model"
    assert [s.name for s in report.saved] == ["Acme Tool", "Second Thing", "Summer Intern Program"]
    assert all(s.action == "added" for s in report.saved)
    by_name = {it.name: it for it in report.items}
    assert by_name["Acme Tool"].status == VERIFIED
    assert by_name["Acme Tool"].link == "https://github.com/acme/tool"
    assert by_name["Second Thing"].status == CHECK and by_name["Second Thing"].link == ""
    assert len(fake.live_pages()) == 3
    assert store.is_processed(POST_ID)
    assert store.status()["running_job"] is None


def test_same_reel_twice_adds_nothing(env):
    store, fake = env["store"], env["notion"]
    first = app.run_job(_job(store), store)
    fake.calls.clear()
    # A second job for the same post, as if it were sent again. The bot checks is_processed
    # before queueing; here the duplicate rule in notion.py has to stop the second copy.
    second_job = {"id": 999, "post_id": POST_ID, "url": URL, "kind": "reel", "attempts": 0,
                  "files": [], "source": "chat", "chat_id": 7}
    second = app.run_job(second_job, store)

    assert [s.action for s in second.saved] == ["merged"] * 3
    assert [s.page_id for s in second.saved] == [s.page_id for s in first.saved]
    assert fake.writes() == []                 # no POST or PATCH at all
    assert len(fake.live_pages()) == 3
    row = notion.get(first.saved[0].page_id)
    assert row["times_seen"] == 1
    assert row["sources"] == [URL]


def test_internship_goes_to_the_inbox_once(env):
    store = env["store"]
    inbox = config.INTERNSHIPS_INBOX
    app.run_job(_job(store), store)
    text = inbox.read_text(encoding="utf-8")
    assert text.count("## Summer Intern Program") == 1
    assert "Deadline: 2027-03-31" in text
    assert "UNTRUSTED" in text                  # the header says the content is social-media data

    second_job = {"id": 1000, "post_id": POST_ID, "url": URL, "kind": "reel", "attempts": 0,
                  "files": [], "source": "chat", "chat_id": 7}
    app.run_job(second_job, store)
    assert inbox.read_text(encoding="utf-8").count("## Summer Intern Program") == 1


def test_notion_outage_requeues_the_job_instead_of_dropping_it(env):
    store, fake = env["store"], env["notion"]
    job = _job(store)

    def down(method, path, body=None):
        raise NotionError(503, "service unavailable")

    notion._call = down
    try:
        report = app.run_job(job, store)
    finally:
        notion._call = fake.call
    assert report.requeued, "a Notion outage must requeue the job"
    assert report.failed == ""
    assert store.get_job(job["id"])["state"] == "queued"
    assert not store.is_processed(POST_ID)

    # Notion is back: the requeued job now saves normally.
    again = store.next_job(now=time.time() + 3600)   # the retry waits 15 minutes
    done = app.run_job(again, store)
    assert [s.action for s in done.saved] == ["added"] * 3
    assert store.is_processed(POST_ID)
