import datetime as dt
import io
import json
import os
import time
import zipfile
from pathlib import Path

import pytest

from scrollsaver import backlog
from scrollsaver.models import CHECK, Item, ModelUnavailable, Post, QuotaExhausted, Result, VERIFIED
from scrollsaver.store import Store


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    """Share links are resolved with a GET; tests use the address as-is unless they say otherwise."""
    monkeypatch.setattr("scrollsaver.download.resolve_share", lambda url: url)


class FakeStore:
    def __init__(self, processed=(), active=()):
        self.processed = set(processed)
        self.active = set(active)
        self.queued = []
        self.marked = []

    def is_processed(self, post_id):
        return post_id in self.processed

    def record_outcome(self, post_id, outcome, detail=""):
        self.outcomes = getattr(self, "outcomes", []) + [(post_id, outcome, detail)]

    def find_active(self, post_id):
        return {"post_id": post_id} if post_id in self.active else None

    def add_job(self, post_id, *, url="", kind="reel", chat_id=None, source="chat", not_before=0.0, **_):
        self.queued.append({"post_id": post_id, "url": url, "kind": kind, "source": source,
                            "not_before": not_before})
        return len(self.queued)

    def mark_processed(self, post_id, source="chat"):
        self.marked.append(post_id)


def _message(sender, ms, content=None, share=None):
    msg = {"sender_name": sender, "timestamp_ms": ms}
    if content is not None:
        msg["content"] = content
    if share is not None:
        msg["share"] = share
    return msg


def _payload(messages):
    return json.dumps({"participants": [], "messages": messages}).encode("utf-8")


def _build_zip(path: Path, files: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return path


BASE = "your_instagram_activity/messages/inbox/"
T0 = 1_765_000_000_000  # ms


def _sample_files():
    # Resources thread: reel, post with tracking params, share link, GitHub repo, website (other),
    # a repeat of the reel, and a caption with mojibake ("José" written as latin-1 of utf-8 bytes).
    resources = [
        _message("Alice", T0, share={"link": "https://www.instagram.com/reel/AAA111/?igsh=zz",
                                     "share_text": "Caption about JosÃ© tools"}),
        _message("Bob", T0 + 1000, content="look https://www.instagram.com/p/BBB222/?utm_source=x"),
        _message("Bob", T0 + 2000, share={"link": "https://www.instagram.com/share/abc123"}),
        _message("Alice", T0 + 3000, content="repo https://github.com/anthropics/skills.git and site https://example.com/x"),
        _message("Alice", T0 + 4000, share={"link": "https://www.instagram.com/reel/AAA111/"}),
    ]
    friends = [_message("Carol", T0, share={"link": "https://www.instagram.com/reel/SECRET99/"})]
    return {
        BASE + "resources_111/message_1.json": _payload(resources),
        BASE + "friends_222/message_1.json": _payload(friends),
        # A path-traversal entry must be ignored, even if it names the right thread.
        "../evil/messages/inbox/resources_9/message_1.json": _payload([_message("X", T0, content="https://www.instagram.com/reel/EVIL000/")]),
    }


def test_read_links_zip_reads_only_matching_thread(tmp_path):
    export = _build_zip(tmp_path / "export.zip", _sample_files())
    links, threads = backlog.read_links(export, "Resources")
    assert threads == 1
    urls = {link.url for link in links}
    assert "https://www.instagram.com/reel/SECRET99" not in " ".join(urls)
    assert not any("EVIL000" in u for u in urls)
    kinds = {link.kind for link in links}
    assert {"reel", "post", "share", "other"} <= kinds


def test_links_are_cleaned_newest_first_and_repaired(tmp_path):
    export = _build_zip(tmp_path / "export.zip", _sample_files())
    links, _ = backlog.read_links(export, "Resources")
    stamps = [link.timestamp for link in links]
    assert stamps == sorted(stamps, reverse=True)
    post = next(link for link in links if link.kind == "post")
    assert post.url == "https://www.instagram.com/p/BBB222"  # tracking param and trailing slash removed
    reel = next(link for link in links if link.kind == "reel" and link.caption)
    assert reel.caption == "Caption about José tools"


def test_group_match_is_case_insensitive_and_folder_export_works(tmp_path):
    folder = tmp_path / "export"
    for name, data in _sample_files().items():
        if name.startswith("../"):
            continue
        target = folder / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    links, threads = backlog.read_links(folder, "resources")
    assert threads == 1
    assert len(links) > 0
    assert not any("SECRET99" in link.url for link in links)


def test_missing_group_reads_nothing(tmp_path):
    export = _build_zip(tmp_path / "export.zip", _sample_files())
    links, threads = backlog.read_links(export, "Nonexistent")
    assert (links, threads) == ([], 0)


def test_dry_run_counts_repeats_and_processed(tmp_path):
    export = _build_zip(tmp_path / "export.zip", _sample_files())
    links, threads = backlog.read_links(export, "Resources")
    store = FakeStore(processed={"BBB222"})
    report = backlog.dry_run(links, threads, "Resources", store, daily=2)
    assert report.reels == 2 and report.posts == 1 and report.shares == 1 and report.other == 2
    assert report.repeats == 1              # AAA111 appears twice
    assert report.already_processed == 1    # BBB222
    assert report.to_process == 2           # AAA111 and the share link
    assert report.expected_days == 1
    assert report.first and report.last and report.first <= report.last
    assert store.queued == []               # dry run writes nothing
    text = "\n".join(report.lines())
    assert "Alice" not in text and "Bob" not in text  # names are never printed


def test_pending_links_skip_processed_and_other(tmp_path):
    export = _build_zip(tmp_path / "export.zip", _sample_files())
    links, _ = backlog.read_links(export, "Resources")
    pending = backlog.pending_links(links, FakeStore(processed={"BBB222"}))
    ids = [link.post.id for link in pending if link.post]
    assert "BBB222" not in ids
    assert ids.count("AAA111") == 1
    assert all(link.kind != "other" for link in pending)


def test_enqueue_uses_backlog_source_and_newest_first(tmp_path):
    export = _build_zip(tmp_path / "export.zip", _sample_files())
    links, _ = backlog.read_links(export, "Resources")
    store = FakeStore()
    pending = backlog.pending_links(links, store)
    count = backlog.enqueue(pending, store)
    assert count == len(store.queued) == len(pending)
    assert all(job["source"] == "backlog" for job in store.queued)
    assert all(job["kind"] in ("reel", "post") for job in store.queued)
    assert [job["post_id"] for job in store.queued] == [link.post.id for link in pending]


def test_caption_pass_saves_fully_verified_items_only():
    verified = Result(post=Post(id="AAA111", url="u"), items=[Item(name="Tool", status=VERIFIED)])
    doubtful = Result(post=Post(id="BBB222", url="u"), items=[Item(name="Tool", status=CHECK)])
    link_ok = backlog.Link("u1", "reel", Post(id="AAA111", url="u1", kind="reel"), "ig:AAA111", "cap", "a", 1.0)
    link_check = backlog.Link("u2", "post", Post(id="BBB222", url="u2", kind="post"), "ig:BBB222", "cap", "a", 2.0)
    link_nocap = backlog.Link("u3", "reel", Post(id="CCC333", url="u3", kind="reel"), "ig:CCC333", "", "a", 3.0)
    answers = {"AAA111": verified, "BBB222": doubtful}
    saved = []
    store = FakeStore()
    done, remaining = backlog.caption_pass(
        [link_ok, link_check, link_nocap], store,
        lambda post, caption: answers.get(post.id),
        saved.append, sleep=lambda s: None)
    assert done == ["AAA111"]
    assert saved == [verified]
    assert store.marked == ["AAA111"]
    assert [link.post.id for link in remaining] == ["BBB222", "CCC333"]


T0 = time.mktime(dt.datetime(2026, 12, 8, 10, 0).timetuple())


def _budget(tmp_path, daily=2, clock=None):
    store = Store(tmp_path / "state.db")
    budget = backlog.DailyBudget(store, now=lambda: clock["t"])
    budget.set_daily(daily)
    return store, budget


def test_daily_budget_caps_and_resets_next_day(tmp_path):
    clock = {"t": T0}
    _, budget = _budget(tmp_path, daily=2, clock=clock)
    assert budget.take() and budget.take()
    assert not budget.take()
    assert budget.remaining() == 0
    clock["t"] += 24 * 3600
    assert budget.remaining() == 2
    assert budget.take()


def test_daily_budget_survives_a_restart(tmp_path):
    clock = {"t": T0}
    _, budget = _budget(tmp_path, daily=2, clock=clock)
    budget.take()
    budget.take()
    fresh = backlog.DailyBudget(Store(tmp_path / "state.db"), now=lambda: clock["t"])  # a new process
    assert fresh.daily == 2 and fresh.remaining() == 0
    assert fresh.take() is False


def test_daily_budget_defaults_to_sixty(tmp_path):
    assert backlog.DailyBudget(Store(tmp_path / "state.db")).daily == 60 == backlog.DEFAULT_DAILY


def test_corrupt_budget_fails_closed(tmp_path):
    clock = {"t": T0}
    store, budget = _budget(tmp_path, daily=3, clock=clock)
    store.set_kv(backlog.BUDGET_KEY, "{not json")
    assert budget.remaining() == 0 and budget.take() is False


def test_pacing_pause_then_go_then_cap_then_midnight(tmp_path):
    clock = {"t": T0}
    _, budget = _budget(tmp_path, daily=2, clock=clock)
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    assert backlog.pacing(budget, inbox, now=T0) == ("", 0.0)
    budget.take()
    reason, until = backlog.pacing(budget, inbox, now=T0 + 10)
    assert reason == "pause between downloads" and until == T0 + 45
    assert backlog.pacing(budget, inbox, now=T0 + 45) == ("", 0.0)
    budget.take()
    reason, until = backlog.pacing(budget, inbox, now=T0 + 100)
    assert reason.startswith("daily cap of 2") and until > T0 + 100
    assert dt.datetime.fromtimestamp(until).hour == 0  # resumes at local midnight


def test_pacing_waits_while_another_downloader_runs(tmp_path):
    clock = {"t": T0}
    _, budget = _budget(tmp_path, daily=5, clock=clock)
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    fresh = inbox / "reel.mp4"
    fresh.write_bytes(b"x")
    os.utime(fresh, (T0 + 60, T0 + 60))  # the other tool wrote into its folder at T0+60
    assert backlog.pacing(budget, inbox, now=T0 + 60) == ("another downloader is running", T0 + 120)
    assert budget.remaining() == 5  # waiting uses no cap
    assert backlog.pacing(budget, inbox, now=T0 + 60 + 301) == ("", 0.0)  # quiet for five minutes


def test_pending_links_dedupe_share_links_on_the_real_reel(tmp_path, monkeypatch):
    real = {"https://www.instagram.com/share/aaa111": "https://www.instagram.com/reel/ZZZ999/",
            "https://www.instagram.com/share/bbb222": "https://www.instagram.com/reel/ZZZ999/"}
    monkeypatch.setattr("scrollsaver.download.resolve_share", lambda url: real.get(url, url))
    payload = _payload([
        _message("Alice", T0, share={"link": "https://www.instagram.com/share/aaa111"}),
        _message("Alice", T0 + 1, share={"link": "https://www.instagram.com/share/bbb222"}),
    ])
    export = _build_zip(tmp_path / "export.zip", {BASE + "resources_1/message_1.json": payload})
    links, _ = backlog.read_links(export, "Resources")
    store = FakeStore()
    cache = {}
    assert len(backlog.pending_links(links, store, cache)) == 1
    assert backlog.enqueue(links, store, cache=cache) == 1
    assert store.queued[0]["post_id"] == "ZZZ999" and store.queued[0]["source"] == "backlog"


def test_already_done_stops_a_queued_share_of_a_processed_reel(tmp_path, monkeypatch):
    monkeypatch.setattr("scrollsaver.download.resolve_share", lambda url: "https://www.instagram.com/reel/BBB222/")
    job = {"post_id": "share-0123456789ab", "url": "https://www.instagram.com/share/abc", "kind": "reel"}
    assert backlog.already_done(FakeStore(processed={"BBB222"}), job) is True
    assert backlog.already_done(FakeStore(), job) is False


def test_caption_pass_stops_at_quota_and_is_paced_and_capped(tmp_path):
    links = [backlog.Link(f"u{i}", "reel", Post(id=f"P{i}", url=f"u{i}", kind="reel"), f"ig:P{i}", "cap", "a", 1.0)
             for i in range(4)]
    verified = Result(post=Post(id="P0", url="u"), items=[Item(name="Tool", status=VERIFIED)])
    sleeps, calls = [], []

    def process_caption(post, caption):
        calls.append(post.id)
        if post.id == "P1":
            raise QuotaExhausted()
        return verified

    done, remaining = backlog.caption_pass(links, FakeStore(), process_caption, lambda r: None,
                                           pause=15, sleep=sleeps.append)
    assert done == ["P0"]
    assert calls == ["P0", "P1"]                      # stopped at the quota error: P2 and P3 not tried
    assert [link.post.id for link in remaining] == ["P1", "P2", "P3"]
    assert sleeps == [15]                             # one pause between the two model calls

    calls.clear()
    done, remaining = backlog.caption_pass(links, FakeStore(), lambda p, c: (calls.append(p.id), None)[1],
                                           lambda r: None, limit=2, pause=0, sleep=lambda s: None)
    assert calls == ["P0", "P1"] and len(remaining) == 4  # the per-run cap


def test_caption_pass_survives_model_unavailable(tmp_path):
    link = backlog.Link("u1", "reel", Post(id="P1", url="u1", kind="reel"), "ig:P1", "cap", "a", 1.0)

    def boom(post, caption):
        raise ModelUnavailable()

    done, remaining = backlog.caption_pass([link], FakeStore(), boom, lambda r: None, sleep=lambda s: None)
    assert done == [] and remaining == [link]


def test_share_links_get_distinct_ids_and_are_all_queued(tmp_path, monkeypatch):
    monkeypatch.setattr("scrollsaver.download.resolve_share", lambda url: url)  # no network
    payload = _payload([
        _message("Alice", T0, share={"link": "https://www.instagram.com/share/aaa111"}),
        _message("Alice", T0 + 1, share={"link": "https://www.instagram.com/share/bbb222"}),
    ])
    export = _build_zip(tmp_path / "export.zip", {BASE + "resources_1/message_1.json": payload})
    links, _ = backlog.read_links(export, "Resources")
    assert len({link.post.id for link in links}) == 2
    store = FakeStore()
    assert backlog.enqueue(backlog.pending_links(links, store), store) == 2
    assert len({job["post_id"] for job in store.queued}) == 2


def test_group_match_ignores_spaces_and_punctuation():
    assert backlog._thread_matches("myresources_123", "My Resources")
    assert backlog._thread_matches("resources_9", "Resources")
    assert not backlog._thread_matches("resources2_9", "Resources")
    assert not backlog._thread_matches("friends_222", "Resources")


def test_other_downloader_busy_ignores_a_missing_folder(tmp_path):
    assert backlog.other_downloader_busy(tmp_path / "missing") is False


def test_summary_lists_skipped_items(tmp_path):
    report = backlog.DryRun(group="Resources", links=2, reels=2)
    path = backlog.write_summary(tmp_path / "summary.md", report,
                                 [("AAA111", "saved", "2 items"), ("MEME1", "skipped", "meme"),
                                  ("", "other", "github.com")])
    text = path.read_text(encoding="utf-8")
    assert "MEME1: meme" in text
    assert "saved: 1" in text
    assert "- github.com" in text


def test_mojibake_fix_leaves_plain_text_alone():
    assert backlog._fix_mojibake("JosÃ©") == "José"
    assert backlog._fix_mojibake("plain") == "plain"


# ---- regressions

def test_dry_run_creates_no_state_db(tmp_path, monkeypatch):
    from scrollsaver import config
    state = tmp_path / "state"
    monkeypatch.setattr(config, "STATE_DIR", state)
    monkeypatch.setattr(config, "DB_PATH", state / "state.db")
    export = _build_zip(tmp_path / "export.zip", _sample_files())
    assert backlog.main(["dry-run", str(export)]) == 0
    assert not state.exists()  # dry run writes nothing, not even the state folder


def test_dry_run_reads_processed_from_existing_db_without_writing(tmp_path, monkeypatch):
    from scrollsaver import config
    from scrollsaver.store import Store
    db = tmp_path / "state.db"
    Store(db).mark_processed("BBB222", "chat")
    monkeypatch.setattr(config, "DB_PATH", db)
    store = backlog.read_only_store()
    assert store.is_processed("BBB222") is True
    assert store.is_processed("AAA111") is False
    export = _build_zip(tmp_path / "export.zip", _sample_files())
    links, threads = backlog.read_links(export, "Resources")
    assert backlog.dry_run(links, threads, "Resources", store, daily=2).already_processed == 1


def test_oversized_zip_entry_is_refused_not_inflated(tmp_path, monkeypatch):
    monkeypatch.setattr(backlog, "MAX_ENTRY_BYTES", 1024)
    big = _payload([_message("Alice", T0, content="x" * 50_000 + " https://www.instagram.com/reel/AAA111/")])
    path = tmp_path / "bomb.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(BASE + "resources_1/message_1.json", big)
    assert path.stat().st_size < 1024 * 1024  # highly compressible: tiny on disk
    with pytest.raises(ValueError):
        backlog.read_links(path, "Resources")


def test_urls_in_shared_caption_are_not_links(tmp_path):
    payload = _payload([_message("Alice", T0, share={
        "link": "https://www.instagram.com/reel/AAA111/",
        "share_text": "Also see https://www.instagram.com/reel/ZZZ999/ and https://github.com/a/b",
    })])
    export = _build_zip(tmp_path / "export.zip", {BASE + "resources_1/message_1.json": payload})
    links, _ = backlog.read_links(export, "Resources")
    urls = " ".join(link.url for link in links)
    assert "ZZZ999" not in urls and "github.com" not in urls
    assert [link.post.id for link in links if link.post] == ["AAA111"]


def test_import_refuses_when_more_than_one_thread_matches(tmp_path, monkeypatch):
    from scrollsaver import config
    state = tmp_path / "state"
    monkeypatch.setattr(config, "STATE_DIR", state)
    monkeypatch.setattr(config, "DB_PATH", state / "state.db")
    export = _build_zip(tmp_path / "export.zip", {
        BASE + "resources_1/message_1.json": _payload([_message("Alice", T0, content="https://www.instagram.com/reel/AAA111/")]),
        BASE + "resources_2/message_1.json": _payload([_message("Bob", T0, content="https://www.instagram.com/reel/BBB222/")]),
    })
    assert backlog.main(["import", str(export), "--accepted"]) == 2
    assert not state.exists()


def test_import_refuses_a_daily_cap_below_one(tmp_path, monkeypatch):
    from scrollsaver import config
    state = tmp_path / "state"
    monkeypatch.setattr(config, "STATE_DIR", state)
    monkeypatch.setattr(config, "DB_PATH", state / "state.db")
    export = _build_zip(tmp_path / "export.zip", _sample_files())
    assert backlog.main(["import", str(export), "--accepted", "--daily", "0"]) == 2
    assert not state.exists()


def test_caption_pass_skips_links_that_already_have_a_job(tmp_path):
    calls = []
    verified = Result(post=Post(id="AAA111", url="u"), items=[Item(name="Tool", status=VERIFIED)])
    link = backlog.Link("u1", "reel", Post(id="AAA111", url="u1", kind="reel"), "ig:AAA111", "cap", "a", 1.0)
    store = FakeStore(active={"AAA111"})
    saved = []
    done, remaining = backlog.caption_pass([link], store, lambda post, caption: calls.append(post) or verified, saved.append)
    assert calls == [] and saved == [] and done == []
    assert [item.post.id for item in remaining] == ["AAA111"]


def test_share_link_never_takes_the_caption_pass(tmp_path):
    calls = []
    link = backlog.Link("https://www.instagram.com/share/x", "share", Post(id="share-1", url="u", kind="reel"),
                        "share:x", "cap", "a", 1.0)
    store = FakeStore()
    done, remaining = backlog.caption_pass([link], store, lambda post, caption: calls.append(post), lambda r: None)
    assert calls == [] and done == [] and store.marked == []
    assert remaining == [link]


def test_resolved_share_of_processed_reel_is_not_queued_again(tmp_path, monkeypatch):
    monkeypatch.setattr("scrollsaver.download.resolve_share", lambda url: "https://www.instagram.com/reel/BBB222/")
    link = backlog.Link("https://www.instagram.com/share/abc", "share", Post(id="share-1", url="u", kind="reel"),
                        "share:abc", "", "a", 1.0)
    store = FakeStore(processed={"BBB222"})
    assert backlog.enqueue([link], store) == 0
    assert store.queued == []


def test_enqueue_counts_only_jobs_that_were_added(tmp_path):
    class DuplicateStore(FakeStore):
        def add_job(self, post_id, **kwargs):
            return None  # Store returns None for a post that is already queued or running

    export = _build_zip(tmp_path / "export.zip", _sample_files())
    links, _ = backlog.read_links(export, "Resources")
    assert backlog.enqueue(backlog.pending_links(links, DuplicateStore()), DuplicateStore()) == 0


def test_enqueue_without_pacing_is_due_now(tmp_path):
    export = _build_zip(tmp_path / "export.zip", _sample_files())
    links, _ = backlog.read_links(export, "Resources")
    store = FakeStore()
    backlog.enqueue(backlog.pending_links(links, store), store)
    assert all(job["not_before"] == 0.0 for job in store.queued)


def test_import_command_runs_capped_caption_pass_queues_rest_and_writes_summary(tmp_path, monkeypatch):
    from scrollsaver import config
    monkeypatch.setattr(config, "STATE_DIR", tmp_path)
    store = Store(tmp_path / "state.db")
    monkeypatch.setattr(backlog, "_require_store", lambda: store)
    calls = []

    def process_caption(post, caption):
        calls.append(post.id)
        raise QuotaExhausted()  # the free models are out: the pass must stop here

    monkeypatch.setattr(backlog, "_caption_deps", lambda: (process_caption, lambda r: None))
    payload = _payload([
        _message("Alice", T0, share={"link": "https://www.instagram.com/reel/AAA111/", "share_text": "Tool X docs"}),
        _message("Bob", T0 + 1, share={"link": "https://www.instagram.com/reel/BBB222/", "share_text": "Tool Y docs"}),
    ])
    export = _build_zip(tmp_path / "export.zip", {BASE + "resources_1/message_1.json": payload})
    assert backlog.main(["import", str(export), "--accepted", "--daily", "7"]) == 0
    assert len(calls) == 1                                     # one call, then the quota stopped the pass
    assert backlog.DailyBudget(store).daily == 7               # the cap the worker will enforce
    assert store.count_queued(("backlog",)) >= 1               # the rest are queued, nothing dropped
    summary = tmp_path / f"backlog-summary-{dt.date.today().isoformat()}.md"
    assert summary.exists() and "still queued:" in summary.read_text(encoding="utf-8")


def test_downloads_in_reel_folders_are_seen(tmp_path):
    inbox = tmp_path / "inbox"
    (inbox / "r021").mkdir(parents=True)
    video = inbox / "r021" / "video.mp4"  # one folder per reel
    video.write_bytes(b"x")
    os.utime(video, (T0 + 60, T0 + 60))
    assert backlog.other_downloader_busy(inbox, now=T0 + 60) is True
    assert backlog.other_downloader_busy(inbox, now=T0 + 60 + 301) is False
    deep = tmp_path / "inbox2" / "r021" / "x"
    deep.mkdir(parents=True)
    too_deep = deep / "a.txt"
    too_deep.write_bytes(b"x")
    os.utime(too_deep, (T0 + 60, T0 + 60))
    assert backlog.other_downloader_busy(tmp_path / "inbox2", now=T0 + 60) is False  # nothing deeper than a reel folder


def test_dry_run_without_cache_never_fetches_share_links(tmp_path, monkeypatch):
    def no_fetch(url):
        raise AssertionError("the dry run must not fetch from Instagram")

    monkeypatch.setattr("scrollsaver.download.resolve_share", no_fetch)
    payload = _payload([
        _message("Alice", T0, share={"link": "https://www.instagram.com/share/aaa111"}),
        _message("Alice", T0 + 1, share={"link": "https://www.instagram.com/share/bbb222"}),
    ])
    export = _build_zip(tmp_path / "export.zip", {BASE + "resources_1/message_1.json": payload})
    links, threads = backlog.read_links(export, "Resources")
    report = backlog.dry_run(links, threads, "Resources", FakeStore())
    assert report.to_process == 2
