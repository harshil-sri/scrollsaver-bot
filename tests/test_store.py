import time

from scrollsaver.store import Store


def make(tmp_path):
    return Store(tmp_path / "state.db")


def test_add_job_once_per_active_post(tmp_path):
    store = make(tmp_path)
    first = store.add_job("ABC", url="https://www.instagram.com/reel/ABC/", kind="reel", chat_id=1)
    assert first is not None
    assert store.add_job("ABC", url="https://www.instagram.com/reel/ABC/", kind="reel", chat_id=1) is None
    job = store.next_job()
    assert job["id"] == first and job["state"] == "running"
    # still running: a second copy is refused too
    assert store.add_job("ABC") is None
    store.finish_job(first)
    assert store.add_job("ABC") is not None  # done jobs do not block a new job


def test_processed_marks(tmp_path):
    store = make(tmp_path)
    assert not store.is_processed("ABC")
    store.mark_processed("ABC")
    store.mark_processed("ABC")  # twice is fine
    assert store.is_processed("ABC")


def test_chat_jobs_go_before_backlog_and_respect_not_before(tmp_path):
    store = make(tmp_path)
    store.add_job("old", source="backlog", chat_id=None)
    store.add_job("later", source="chat", chat_id=1, not_before=time.time() + 3600)
    store.add_job("new", source="chat", chat_id=1)
    assert store.next_job()["post_id"] == "new"
    # "later" is not due yet, so the backlog job is next
    assert store.next_job()["post_id"] == "old"
    assert store.next_job() is None


def test_requeue_and_attempts(tmp_path):
    store = make(tmp_path)
    jid = store.add_job("A")
    store.next_job()
    store.requeue(jid, delay=0, error="temporary", count_attempt=True)
    job = store.get_job(jid)
    assert job["state"] == "queued" and job["attempts"] == 1 and job["error"] == "temporary"
    store.next_job()
    store.requeue(jid, delay=0, error="quota", count_attempt=False)
    assert store.get_job(jid)["attempts"] == 1


def test_recover_running_after_crash(tmp_path):
    store = make(tmp_path)
    jid = store.add_job("A")
    store.next_job()
    assert store.recover_running() == 1
    assert store.get_job(jid)["state"] == "queued"


def test_files_and_album_append(tmp_path):
    store = make(tmp_path)
    jid = store.add_job("upload-1", kind="upload", files=[tmp_path / "a.jpg"], caption="")
    assert store.append_files(jid, [tmp_path / "b.jpg"], caption="two pics")
    job = store.find_active("upload-1")
    assert job["files"] == [str(tmp_path / "a.jpg"), str(tmp_path / "b.jpg")]
    assert job["caption"] == "two pics"
    store.next_job()
    assert store.append_files(jid, [tmp_path / "c.jpg"]) is False  # running jobs take no more files


def test_offset_and_reports(tmp_path):
    store = make(tmp_path)
    assert store.get_offset() == 0
    store.set_offset(42)
    assert store.get_offset() == 42
    entries = [{"page_id": "p1", "name": "Tool A", "status": "Verified"}]
    store.save_report(7, 100, "https://www.instagram.com/reel/X/", entries)
    store.save_report(7, 101, "https://www.instagram.com/reel/Y/", [{"page_id": "p2", "name": "B", "status": "To-do"}])
    assert store.get_report(7, 100)["entries"] == entries
    assert store.get_report(8, 100) is None
    assert store.latest_report(7)["message_id"] == 101
    assert store.latest_report(9) is None


def test_status_reports_waiting_job(tmp_path):
    store = make(tmp_path)
    store.add_job("A")
    jid = store.add_job("B")
    store.next_job()  # A is now running
    store.requeue(jid, delay=3600, error="quota")  # B waits for an hour
    st = store.status()
    assert st["running"] == 1 and st["queued"] == 1
    assert st["running_job"]["post_id"] == "A"
    assert st["next_job"]["post_id"] == "B" and st["next_job"]["error"] == "quota"


def test_errors_are_redacted_and_short(tmp_path, monkeypatch):
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-secret-value-123")
    store = make(tmp_path)
    jid = store.add_job("A")
    store.next_job()
    store.fail_job(jid, "bad key tvly-secret-value-123 " + "x" * 1000)
    job = store.get_job(jid)
    assert "tvly-secret-value-123" not in job["error"]
    assert len(job["error"]) <= 300


def test_restarts_count_as_attempts_and_a_crashing_job_is_failed(tmp_path):
    store = make(tmp_path)
    jid = store.add_job("CRASH")
    for _ in range(3):
        store.next_job()
        store.recover_running(max_attempts=3)
    job = store.get_job(jid)
    assert job["state"] == "failed"
    assert job["attempts"] == 3
    assert store.next_job() is None
