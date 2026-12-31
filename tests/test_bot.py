import datetime as dt
import hashlib
import sys
import time
import types
from pathlib import Path

import pytest
import requests

from scrollsaver import app, backlog
from scrollsaver import bot as bot_mod
from scrollsaver import config, keys
from scrollsaver.bot import Bot, Telegram, TelegramError, format_report, load_owner, split_text
from scrollsaver.models import TODO, VERIFIED, Item, Result, Saved
from scrollsaver.store import Store

OWNER = 555
CHAT = OWNER  # private chat id equals the user id
REEL = "https://www.instagram.com/reel/ABC123/?igsh=zz"


class FakeTG:
    def __init__(self):
        self.sent = []          # (chat_id, text, message_id)
        self.updates = []
        self.downloads = []
        self._next_id = 900

    def call(self, method, http_timeout=65, **params):
        if method == "getUpdates":
            out, self.updates = self.updates, []
            return out
        if method == "sendMessage":
            self._next_id += 1
            self.sent.append((params["chat_id"], params["text"], self._next_id))
            return {"message_id": self._next_id}
        raise TelegramError(f"unexpected {method}")

    def download(self, file_id, dest):
        Path(dest).write_bytes(b"data")
        self.downloads.append(file_id)
        return Path(dest)

    def texts(self):
        return [t for _, t, _ in self.sent]


class FakeNotion:
    def __init__(self, status=VERIFIED):
        self.status = status
        self.calls = []

    def save(self, items, source_url):
        self.calls.append(("save", source_url))
        return [Saved(page_id=f"page-{i}", name=it.name, action="added", status=it.status, link=it.link)
                for i, it in enumerate(items, 1)]

    def fix_link(self, page_id, url):
        self.calls.append(("fix", page_id, url))

    def remove(self, page_id, source_url=""):
        self.calls.append(("remove", page_id, source_url))

    def complete_todo(self, page_id, url):
        self.calls.append(("todo", page_id, url))

    def ensure_database(self):
        return "db"


class FakePipeline:
    def __init__(self, items=None):
        self.items = items if items is not None else [
            Item(name="Tool A", type="Repo", status=VERIFIED, link="https://github.com/a/tool-a")]

    def process(self, post, workdir, media=None):
        return Result(post=post, items=list(self.items))

    def process_caption(self, post, caption, uploader=""):
        return Result(post=post, items=list(self.items))


class FakeDownload(types.ModuleType):
    pass


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "WORK_DIR", tmp_path / "work")
    fake_download = FakeDownload("scrollsaver.download")

    def parse_links(text):
        posts = []
        for url in keys.find_urls(text):
            post = keys.instagram_post(url)
            if post and all(p.id != post.id for p in posts):
                posts.append(post)
        return posts

    fake_download.parse_links = parse_links
    monkeypatch.setitem(sys.modules, "scrollsaver.download", fake_download)
    tg = FakeTG()
    store = Store(tmp_path / "state.db")
    notion = FakeNotion()
    bot = Bot(tg, store, OWNER, notion=notion, pipeline=FakePipeline())
    return bot, tg, store, notion


def text_update(update_id, text, message_id=1, reply_to=None, sender=OWNER, chat_type="private"):
    msg = {"message_id": message_id, "chat": {"id": CHAT, "type": chat_type}, "from": {"id": sender}, "text": text}
    if reply_to:
        msg["reply_to_message"] = {"message_id": reply_to}
    return {"update_id": update_id, "message": msg}


def photo_update(update_id, message_id, group=None, caption=None, size=1000):
    msg = {"message_id": message_id, "chat": {"id": CHAT, "type": "private"}, "from": {"id": OWNER},
           "photo": [{"file_id": f"small-{message_id}", "file_size": 10},
                     {"file_id": f"big-{message_id}", "file_size": size}]}
    if group:
        msg["media_group_id"] = group
    if caption:
        msg["caption"] = caption
    return {"update_id": update_id, "message": msg}


def test_other_users_and_groups_are_ignored(setup):
    bot, tg, store, _ = setup
    tg.updates = [text_update(1, REEL, sender=999), text_update(2, REEL, chat_type="group")]
    bot.poll_once()
    assert store.status()["queued"] == 0
    assert tg.sent == []
    assert store.get_offset() == 3  # the offset still moves on


def test_link_is_queued_and_offset_saved(setup):
    bot, tg, store, _ = setup
    tg.updates = [text_update(10, REEL)]
    bot.poll_once()
    assert store.get_offset() == 11
    assert store.status()["queued"] == 1
    assert tg.texts() == ["Queued 1."]


def test_same_link_twice_adds_nothing(setup):
    bot, tg, store, _ = setup
    tg.updates = [text_update(1, REEL), text_update(2, REEL, message_id=2)]
    bot.poll_once()
    assert store.status()["queued"] == 1
    assert "Already in the queue: 1." in tg.texts()[-1]


def test_processed_post_says_already_saved(setup):
    bot, tg, store, _ = setup
    store.mark_processed("ABC123")
    tg.updates = [text_update(1, REEL)]
    bot.poll_once()
    assert store.status()["queued"] == 0
    assert tg.texts() == ["Already saved 1."]


def test_album_becomes_one_job_with_all_photos(setup, tmp_path):
    bot, tg, store, _ = setup
    tg.updates = [photo_update(1, 11, group="G1", caption="my notes"), photo_update(2, 12, group="G1")]
    bot.poll_once()
    assert store.status()["queued"] == 1
    queued = store.next_job(now=1e12)  # the album waits a few seconds; look well past that
    assert len(queued["files"]) == 2
    assert queued["caption"] == "my notes"
    assert len(tg.downloads) == 2
    assert tg.texts() == ["Got it. Working on it."]  # said once


def test_too_big_file_is_refused(setup):
    bot, tg, store, _ = setup
    tg.updates = [photo_update(1, 11, size=21 * 1024 * 1024)]
    bot.poll_once()
    assert store.status()["queued"] == 0
    assert "20 MB" in tg.texts()[0]


def test_worker_sends_report_and_remembers_rows(setup):
    bot, tg, store, notion = setup
    tg.updates = [text_update(1, REEL)]
    bot.poll_once()
    assert bot.worker_once() is True
    assert bot.worker_once() is False
    texts = tg.texts()
    assert any(t.startswith("Saved 1 item(s):") and "Tool A | Repo | Verified" in t for t in texts)
    report_msg = next(mid for _, t, mid in tg.sent if t.startswith("Saved"))
    report = store.get_report(CHAT, report_msg)
    assert report["entries"] == [{"page_id": "page-1", "name": "Tool A", "status": VERIFIED}]
    assert store.is_processed("ABC123")


def test_fix_replies_to_report_and_cleans_link(setup):
    bot, tg, store, notion = setup
    store.save_report(CHAT, 500, REEL, [{"page_id": "page-1", "name": "Tool A", "status": VERIFIED}])
    tg.updates = [text_update(1, "fix 1 example.com/x?utm_source=ig", reply_to=500)]
    bot.poll_once()
    assert ("fix", "page-1", "https://example.com/x") in notion.calls
    assert tg.texts()[-1] == "Fixed 1: Tool A -> https://example.com/x"


def test_remove_uses_latest_report_when_not_a_reply(setup):
    bot, tg, store, notion = setup
    store.save_report(CHAT, 501, REEL, [{"page_id": "page-9", "name": "Old", "status": VERIFIED}])
    tg.updates = [text_update(1, "remove 1")]
    bot.poll_once()
    # The report's reel address goes with the removal, so only that reel's source is dropped.
    assert ("remove", "page-9", REEL) in notion.calls


def test_bad_entry_number_is_reported(setup):
    bot, tg, store, notion = setup
    store.save_report(CHAT, 502, REEL, [{"page_id": "p", "name": "X", "status": VERIFIED}])
    tg.updates = [text_update(1, "remove 4")]
    bot.poll_once()
    assert tg.texts()[-1] == "No entry 4 in that report."
    assert notion.calls == []


def test_link_reply_completes_todo(setup):
    bot, tg, store, notion = setup
    store.save_report(CHAT, 600, REEL, [{"page_id": "page-7", "name": "Hidden tool", "status": TODO}])
    tg.updates = [text_update(1, "https://github.com/Owner/Repo.git", reply_to=600)]
    bot.poll_once()
    assert ("todo", "page-7", "https://github.com/Owner/Repo.git") in notion.calls
    assert store.status()["queued"] == 0  # a non-Instagram link is not treated as a new reel


def test_instagram_reply_to_todo_is_a_new_reel(setup):
    bot, tg, store, notion = setup
    store.save_report(CHAT, 601, REEL, [{"page_id": "page-7", "name": "Hidden", "status": TODO}])
    tg.updates = [text_update(1, "https://www.instagram.com/reel/NEW999/", reply_to=601)]
    bot.poll_once()
    assert store.status()["queued"] == 1
    assert not any(c[0] == "todo" for c in notion.calls)


def test_status_and_help(setup):
    bot, tg, store, _ = setup
    tg.updates = [text_update(1, "status"), text_update(2, "help")]
    bot.poll_once()
    assert tg.texts()[0].startswith("Queued: 0.")
    assert "remove N" in tg.texts()[1]


def test_format_report_marks_merged_and_todo():
    from scrollsaver.app import Report
    report = Report(chat_id=1, post_id="P", source_url=REEL,
                    saved=[Saved("p1", "Tool A", "merged", VERIFIED, "https://a.dev"),
                           Saved("p2", "Hidden", "added", TODO, "")],
                    items=[Item(name="Tool A", type="Tool"), Item(name="Hidden", type="Tip")],
                    warnings=["No speech transcript."])
    text = format_report(report)
    assert "1. Tool A | Tool | Verified | https://a.dev (already saved)" in text
    assert "2. Hidden | Tip | To-do (comment needed) | no link" in text
    assert "reply to this message with the link" in text
    assert "Note: No speech transcript." in text


def test_split_text_keeps_every_line_under_limit():
    lines = [f"{i}. " + "x" * 300 for i in range(40)]
    chunks = split_text("\n".join(lines), limit=4000)
    assert all(len(c) <= 4000 for c in chunks)
    assert "\n".join(chunks).split("\n") == "\n".join(lines).split("\n")


def test_network_error_never_shows_the_token():
    class BadSession:
        def post(self, url, **kw):
            raise requests.ConnectionError(f"Failed to reach {url}")

    tg = Telegram("123456:SECRET-TOKEN-VALUE", session=BadSession())
    with pytest.raises(TelegramError) as err:
        tg.call("getUpdates")
    assert "SECRET-TOKEN-VALUE" not in str(err.value)


def test_owner_id_is_copied_from_the_environment(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "OWNER_FILE", tmp_path / "state" / "owner")
    monkeypatch.setenv(config.OWNER_ID_VAR, "555")
    assert load_owner() == 555
    assert (tmp_path / "state" / "owner").read_text(encoding="utf-8").strip() == "555"


def test_a_wrong_owner_id_is_not_saved(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "OWNER_FILE", tmp_path / "owner")
    monkeypatch.setenv(config.OWNER_ID_VAR, "@someone")
    with pytest.raises(SystemExit):
        load_owner()
    assert not (tmp_path / "owner").exists()


def test_refuses_to_start_without_owner(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "OWNER_FILE", tmp_path / "owner")
    monkeypatch.delenv(config.OWNER_ID_VAR, raising=False)
    with pytest.raises(SystemExit):
        load_owner()


def test_split_text_counts_telegram_utf16_units():
    # 2 emoji per line, each emoji is 2 UTF-16 units; every chunk must fit Telegram's 4096 limit
    emoji_line = "\U0001F600" * 1500
    chunks = split_text("\n".join([emoji_line] * 4), limit=bot_mod.REPORT_LIMIT)
    assert all(len(c.encode("utf-16-le")) // 2 <= 4096 for c in chunks)


def test_split_text_never_sends_an_empty_chunk():
    # a first line of exactly the limit used to produce an empty chunk first
    chunks = split_text("a" * bot_mod.REPORT_LIMIT + "\nb")
    assert chunks == ["a" * bot_mod.REPORT_LIMIT, "b"]


def test_clean_link_rejects_text_that_is_not_a_link():
    assert bot_mod.clean_link("hello") is None
    assert bot_mod.clean_link("javascript:alert(1)") is None
    assert bot_mod.clean_link("https://example.com/x/?utm_source=a") == "https://example.com/x"


# ---------------------------------------------------------------- caption links, albums, empty reports

def test_instagram_link_in_photo_caption_is_queued(setup):
    bot, tg, store, _ = setup
    msg = {"message_id": 7, "chat": {"id": CHAT, "type": "private"}, "from": {"id": OWNER},
           "photo": [{"file_id": "p", "file_size": 10}], "caption": f"look at this {REEL}"}
    bot.handle_update({"update_id": 1, "message": msg})
    assert store.status()["queued"] == 2  # the reel from the caption and the photo itself
    assert tg.texts()[0] == "Queued 1."


def test_late_album_photo_gets_its_own_job(setup):
    bot, tg, store, _ = setup
    bot.handle_update(photo_update(1, 1, group="g1"))
    assert store.next_job(now=time.time() + 60) is not None  # the album job is now running
    bot.handle_update(photo_update(2, 2, group="g1"))
    assert store.status()["queued"] == 1
    assert not any("already being processed" in t for t in tg.texts())
    assert tg.texts().count("Got it. Working on it.") == 2


def test_album_photo_after_the_album_was_saved_is_not_lost(setup):
    bot, tg, store, _ = setup
    base = "upload-" + hashlib.sha1(f"{CHAT}:group:g2".encode("utf-8")).hexdigest()[:16]
    store.mark_processed(base)
    bot.handle_update(photo_update(1, 1, group="g2"))
    assert store.status()["queued"] == 1
    assert not any("Already saved" in t for t in tg.texts())


def test_empty_report_still_tells_the_owner(setup):
    _, tg, store, notion = setup
    bot = Bot(tg, store, OWNER, notion=notion, pipeline=FakePipeline(items=[]))
    bot.handle_update(text_update(1, REEL))
    bot.worker_once()
    assert tg.texts()[-1].startswith("Nothing saved from this post")


def test_empty_report_with_skip_reason_says_why(setup):
    _, tg, store, notion = setup
    bot = Bot(tg, store, OWNER, notion=notion, pipeline=FakePipeline(items=[]))
    report = app.Report(chat_id=CHAT, post_id="ABC123", source_url=REEL, skip_reason="a meme with no resource")
    assert format_report(report) == "No resource in this post: a meme with no resource"


# ---------------------------------------------------------------- start-up exit codes (start.ps1 reads them)

def test_missing_token_exits_with_its_own_code(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "setup_logging", lambda **kw: None)
    monkeypatch.delenv(config.TELEGRAM_TOKEN_VAR, raising=False)
    with pytest.raises(SystemExit) as e:
        bot_mod.main()
    assert e.value.code == bot_mod.EXIT_NO_TOKEN


def test_missing_owner_exits_with_its_own_code(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "setup_logging", lambda **kw: None)
    monkeypatch.setenv(config.TELEGRAM_TOKEN_VAR, "123456789:testtoken")
    monkeypatch.setattr(config, "OWNER_FILE", tmp_path / "owner")
    monkeypatch.delenv(config.OWNER_ID_VAR, raising=False)
    with pytest.raises(SystemExit) as e:
        bot_mod.main()
    assert e.value.code == bot_mod.EXIT_NO_OWNER


def test_second_copy_exits_with_the_lock_code(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "setup_logging", lambda **kw: None)
    monkeypatch.setenv(config.TELEGRAM_TOKEN_VAR, "123456789:testtoken")
    monkeypatch.setattr(config, "OWNER_FILE", tmp_path / "owner")
    (tmp_path / "owner").write_text(f"{OWNER}\n", encoding="utf-8")
    monkeypatch.setattr(config, "STATE_DIR", tmp_path)
    held = bot_mod.acquire_lock()
    try:
        with pytest.raises(SystemExit) as e:
            bot_mod.main()
        assert e.value.code == bot_mod.EXIT_LOCKED
    finally:
        held.close()
    assert len({bot_mod.EXIT_NO_TOKEN, bot_mod.EXIT_NO_OWNER, bot_mod.EXIT_LOCKED}) == 3


# ---------------------------------------------------------------- backlog pacing with a simulated clock

def _chat_job(store, post_id):
    return store.add_job(post_id, url=f"https://www.instagram.com/reel/{post_id}/", kind="reel",
                         chat_id=CHAT, source="chat")


def _backlog_job(store, post_id):
    return store.add_job(post_id, url=f"https://www.instagram.com/reel/{post_id}/", kind="reel",
                         chat_id=None, source="backlog")


def _paced_bot(tmp_path, monkeypatch, clock, store=None, tg=None):
    monkeypatch.setattr(config, "WORK_DIR", tmp_path / "work")
    monkeypatch.setattr(config, "OTHER_DOWNLOADS_DIR", tmp_path / "other-downloads")
    store = store or Store(tmp_path / "state.db")
    tg = tg or FakeTG()
    notion = FakeNotion()
    return Bot(tg, store, OWNER, notion=notion, pipeline=FakePipeline(), clock=lambda: clock["t"]), tg, store


def test_backlog_is_paced_by_the_worker_and_chat_is_never_delayed(tmp_path, monkeypatch):
    clock = {"t": time.mktime(dt.datetime(2026, 12, 8, 10, 0).timetuple())}
    bot, tg, store = _paced_bot(tmp_path, monkeypatch, clock)
    bot.budget.set_daily(2)
    for i in range(4):
        _backlog_job(store, f"B{i}")
    t0 = clock["t"]

    _chat_job(store, "C1")
    assert bot.worker_once() is True                       # chat first, nothing paced yet
    assert store.count_queued(("backlog",)) == 4
    assert bot.worker_once() is True                       # B0 starts; the pause begins
    assert store.count_queued(("backlog",)) == 3

    clock["t"] = t0 + 10                                   # inside the 45 s pause
    _chat_job(store, "C2")
    assert bot.worker_once() is True                       # chat job runs during the pause
    assert bot.worker_once() is False                      # backlog must wait: nothing else to do
    assert store.count_queued(("backlog",)) == 3

    clock["t"] = t0 + 50                                   # pause over: B1 starts (today's cap is now used)
    assert bot.worker_once() is True
    assert store.count_queued(("backlog",)) == 2

    clock["t"] = t0 + 100                                  # cap of 2 reached: the owner hears about it once
    assert bot.worker_once() is False
    assert any(t.startswith("Backlog paused: daily cap of 2") for t in tg.texts())
    assert bot.worker_once() is False
    assert store.count_queued(("backlog",)) == 2
    bot.cmd_status(CHAT)
    assert "Backlog waiting until" in tg.texts()[-1]

    fresh = Bot(tg, store, OWNER, notion=FakeNotion(), pipeline=FakePipeline(), clock=lambda: clock["t"])
    clock["t"] = t0 + 200                                  # a restarted bot keeps the count
    assert fresh.worker_once() is False
    assert store.count_queued(("backlog",)) == 2

    clock["t"] = time.mktime(dt.datetime(2026, 12, 9, 0, 1).timetuple())   # the next local day
    assert fresh.worker_once() is True
    assert store.count_queued(("backlog",)) == 1
    saved = [o["post_id"] for o in store.outcomes() if o["outcome"] == "saved"]
    assert saved == ["B0", "B1", "B2"]


def test_backlog_run_writes_summary_and_says_when_finished(tmp_path, monkeypatch):
    clock = {"t": time.mktime(dt.datetime(2026, 12, 8, 10, 0).timetuple())}
    bot, tg, store = _paced_bot(tmp_path, monkeypatch, clock)
    bot.budget.set_daily(60)
    summary = tmp_path / "summary.md"
    backlog.start_run(store, backlog.DryRun(group="Resources", links=2, reels=2), [], summary)
    _backlog_job(store, "B0")
    _backlog_job(store, "B1")
    bot.worker_once()
    clock["t"] += 100
    bot.worker_once()
    assert store.count_queued(("backlog",)) == 0
    assert tg.texts()[-1].startswith("Backlog finished: 2 done (saved 2")
    text = summary.read_text(encoding="utf-8")
    assert "saved: 2" in text and "still queued: 0" in text


def test_paced_job_already_processed_is_not_downloaded_again(tmp_path, monkeypatch):
    clock = {"t": time.mktime(dt.datetime(2026, 12, 8, 10, 0).timetuple())}
    bot, tg, store = _paced_bot(tmp_path, monkeypatch, clock)
    bot.budget.set_daily(5)
    _backlog_job(store, "B0")
    store.mark_processed("B0")
    assert bot.worker_once() is True
    assert bot.budget.remaining() == 5                     # no download used up
    assert store.outcomes()[-1]["outcome"] == "duplicate"


def test_duplicate_last_backlog_job_still_says_finished(tmp_path, monkeypatch):
    clock = {"t": time.mktime(dt.datetime(2026, 12, 8, 10, 0).timetuple())}
    bot, tg, store = _paced_bot(tmp_path, monkeypatch, clock)
    summary = tmp_path / "summary.md"
    backlog.start_run(store, backlog.DryRun(group="Resources"), [], summary)
    _backlog_job(store, "B0")
    store.mark_processed("B0")
    bot.worker_once()
    assert tg.texts()[-1].startswith("Backlog finished: 1 done")
    assert "- duplicate: 1" in summary.read_text(encoding="utf-8")


def test_no_backlog_download_starts_while_the_models_are_out(tmp_path, monkeypatch):
    clock = {"t": time.mktime(dt.datetime(2026, 12, 8, 10, 0).timetuple())}
    bot, _tg, store = _paced_bot(tmp_path, monkeypatch, clock)
    runs = []

    def out_of_quota(job, store, **kwargs):
        runs.append(job["post_id"])
        store.requeue(job["id"], 3600, error="quota", count_attempt=False)
        return app.Report(chat_id=job["chat_id"], post_id=job["post_id"], source_url=job["url"],
                          requeued="free quota used up", hold=3600)

    monkeypatch.setattr(app, "run_job", out_of_quota)
    for i in range(3):
        _backlog_job(store, f"B{i}")
    assert bot.worker_once() is True
    for later in (50, 600, 3500):                  # long after the normal pause, still held
        clock["t"] += later - (clock["t"] - time.mktime(dt.datetime(2026, 12, 8, 10, 0).timetuple()))
        assert bot.worker_once() is False
    assert runs == ["B0"]
    _chat_job(store, "C1")
    assert bot.worker_once() is True               # the owner's own reel is still tried
    assert runs == ["B0", "C1"]
    clock["t"] += 3700                             # the chat job renewed the hold; now it is over
    assert bot.worker_once() is True
    assert len(runs) == 3
