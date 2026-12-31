import json
import time

from scrollsaver import backlog, progress
from scrollsaver.store import Store


def test_missing_database_and_no_run(tmp_path):
    assert progress.render(tmp_path / "none.db", 0.0) == ["No state database yet."]
    Store(tmp_path / "state.db")
    assert progress.render(tmp_path / "state.db", 0.0) == ["No backlog import has been started."]


def test_shows_counts_queue_and_pause(tmp_path):
    store = Store(tmp_path / "state.db")
    now = time.time()
    store.set_kv(backlog.RUN_KEY, json.dumps({"started": now - 60, "report": {"to_process": 4}}))
    store.record_outcome("abc", "saved", "2 items")
    store.add_job("def",url="https://www.instagram.com/reel/def/", source="backlog")
    backlog.hold(store, now + 3600)

    text = "\n".join(progress.render(tmp_path / "state.db", now + 1))

    assert "1 of 4 finished" in text
    assert "saved: 1" in text
    assert "waiting in queue: 1" in text
    assert "abc" in text
    assert "PAUSED until" in text
    assert "still reading captions" not in text
