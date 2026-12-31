"""Local state in SQLite: processed posts, the job queue, the Telegram offset and report mapping.

One lock and one connection per call, so the poll thread and the worker thread can share a Store.

Public API:
    Store(path=None)                         path defaults to config.DB_PATH
    is_processed(post_id) -> bool
    mark_processed(post_id, source="chat")
    add_job(post_id, *, url="", kind="reel", chat_id=None, source="chat", files=(), caption="",
            not_before=0.0) -> int | None      None if the post is already queued or running
    find_active(post_id) -> dict | None      queued or running job for this post
    append_files(job_id, paths, caption="", not_before=None) -> bool   only while the job is queued
    next_job(now=None, sources=None) -> dict | None   takes the best due job (chat before backlog), marks it running;
                                             sources limits the choice, e.g. ("chat",)
    count_queued(sources=None) -> int
    get_kv(key, default=None) / set_kv(key, value)
    record_outcome(post_id, outcome, detail="") / outcomes() -> list[dict]   backlog results
    finish_job(job_id)
    fail_job(job_id, error)
    requeue(job_id, delay, error="", count_attempt=True)
    recover_running() -> int                 running jobs go back to queued (after a crash)
    get_job(job_id) -> dict | None
    status() -> dict                         counts, running_job, next_job
    get_offset() -> int / set_offset(offset)
    save_report(chat_id, message_id, source_url, entries)   entries: [{"page_id", "name", "status"}]
    get_report(chat_id, message_id) -> dict | None
    latest_report(chat_id) -> dict | None

A job dict has: id, post_id, url, kind, files (list of str), caption, chat_id, source, priority,
state, attempts, not_before (unix time), error, created_at.
"""
import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from . import config

PRIORITY = {"chat": 0, "backlog": 1}

SCHEMA = """
create table if not exists processed (
    post_id text primary key,
    source text not null default 'chat',
    processed_at real not null
);
create table if not exists jobs (
    id integer primary key autoincrement,
    post_id text not null,
    url text not null default '',
    kind text not null default 'reel',
    files text not null default '[]',
    caption text not null default '',
    chat_id integer,
    source text not null default 'chat',
    priority integer not null default 0,
    state text not null default 'queued',
    attempts integer not null default 0,
    not_before real not null default 0,
    error text not null default '',
    created_at real not null
);
create unique index if not exists jobs_one_active_per_post
    on jobs(post_id) where state in ('queued', 'running');
create index if not exists jobs_pick on jobs(state, priority, id);
create table if not exists kv (
    key text primary key,
    value text not null
);
create table if not exists reports (
    chat_id integer not null,
    message_id integer not null,
    source_url text not null default '',
    entries text not null,
    created_at real not null,
    primary key (chat_id, message_id)
);
create table if not exists outcomes (
    id integer primary key autoincrement,
    post_id text not null,
    outcome text not null,
    detail text not null default '',
    at real not null
);
"""


def _row_job(row) -> dict:
    job = dict(row)
    job["files"] = json.loads(job["files"] or "[]")
    return job


class Store:
    def __init__(self, path=None):
        self.path = Path(path) if path else Path(config.DB_PATH)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        conn = self._connect()
        try:
            conn.executescript(SCHEMA)
        finally:
            conn.close()

    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        return conn

    @contextmanager
    def _db(self):
        with self._lock:
            conn = self._connect()
            try:
                with conn:  # commits on success, rolls back on error
                    yield conn
            finally:
                conn.close()

    # processed posts

    def is_processed(self, post_id: str) -> bool:
        with self._db() as db:
            return db.execute("select 1 from processed where post_id = ?", (post_id,)).fetchone() is not None

    def mark_processed(self, post_id: str, source: str = "chat") -> None:
        with self._db() as db:
            db.execute("insert or ignore into processed (post_id, source, processed_at) values (?, ?, ?)",
                       (post_id, source, time.time()))

    # jobs

    def add_job(self, post_id, *, url="", kind="reel", chat_id=None, source="chat", files=(), caption="",
                not_before=0.0):
        """Queue a post. Returns the job id, or None when this post is already queued or running."""
        try:
            with self._db() as db:
                cur = db.execute(
                    "insert into jobs (post_id, url, kind, files, caption, chat_id, source, priority, state, "
                    "attempts, not_before, error, created_at) values (?, ?, ?, ?, ?, ?, ?, ?, 'queued', 0, ?, '', ?)",
                    (post_id, url or "", kind, json.dumps([str(p) for p in files]), caption or "", chat_id,
                     source, PRIORITY.get(source, 2), float(not_before), time.time()))
                return cur.lastrowid
        except sqlite3.IntegrityError:
            return None

    def find_active(self, post_id: str) -> dict | None:
        with self._db() as db:
            row = db.execute("select * from jobs where post_id = ? and state in ('queued', 'running') "
                             "order by id desc limit 1", (post_id,)).fetchone()
            return _row_job(row) if row else None

    def get_job(self, job_id: int) -> dict | None:
        with self._db() as db:
            row = db.execute("select * from jobs where id = ?", (job_id,)).fetchone()
            return _row_job(row) if row else None

    def append_files(self, job_id: int, paths, caption: str = "", not_before: float | None = None) -> bool:
        """Add files to a queued job (albums). Returns False when the job is no longer queued."""
        with self._db() as db:
            row = db.execute("select files, caption from jobs where id = ? and state = 'queued'",
                             (job_id,)).fetchone()
            if row is None:
                return False
            files = json.loads(row["files"] or "[]") + [str(p) for p in paths]
            db.execute("update jobs set files = ?, caption = ?, not_before = coalesce(?, not_before) where id = ?",
                       (json.dumps(files), row["caption"] or caption or "", not_before, job_id))
            return True

    def next_job(self, now: float | None = None, sources=None) -> dict | None:
        """Take the best due job. With sources (e.g. ("chat",)) only jobs from those sources are considered."""
        now = time.time() if now is None else now
        where, params = "", []
        if sources is not None:
            sources = list(sources)
            if not sources:
                return None
            where = f" and source in ({','.join('?' * len(sources))})"
            params = sources
        with self._db() as db:
            row = db.execute("select id from jobs where state = 'queued' and not_before <= ?" + where +
                             " order by priority, id limit 1", (now, *params)).fetchone()
            if row is None:
                return None
            db.execute("update jobs set state = 'running' where id = ?", (row["id"],))
            return _row_job(db.execute("select * from jobs where id = ?", (row["id"],)).fetchone())

    def finish_job(self, job_id: int) -> None:
        with self._db() as db:
            db.execute("update jobs set state = 'done', error = '' where id = ?", (job_id,))

    def fail_job(self, job_id: int, error: str = "") -> None:
        with self._db() as db:
            db.execute("update jobs set state = 'failed', error = ? where id = ?",
                       (config.redact(error)[:300], job_id))

    def requeue(self, job_id: int, delay: float, error: str = "", count_attempt: bool = True) -> None:
        with self._db() as db:
            db.execute("update jobs set state = 'queued', not_before = ?, error = ?, attempts = attempts + ? "
                       "where id = ?", (time.time() + max(0.0, float(delay)), config.redact(error)[:300],
                                        1 if count_attempt else 0, job_id))

    def recover_running(self, max_attempts: int = 3) -> int:
        """Call once at start: jobs left running by a crash go back to the queue and count as an attempt.
        A job that keeps crashing the process is failed after max_attempts, so it cannot loop forever."""
        with self._db() as db:
            rows = db.execute("select id, attempts from jobs where state = 'running'").fetchall()
            for row in rows:
                attempts = row["attempts"] + 1
                if attempts >= max_attempts:
                    db.execute("update jobs set state = 'failed', attempts = ?, error = ? where id = ?",
                               (attempts, "interrupted by restarts too many times", row["id"]))
                else:
                    db.execute("update jobs set state = 'queued', attempts = ? where id = ?", (attempts, row["id"]))
            return len(rows)

    def status(self) -> dict:
        with self._db() as db:
            counts = {r["state"]: r["n"] for r in
                      db.execute("select state, count(*) as n from jobs group by state").fetchall()}
            running = db.execute("select * from jobs where state = 'running' order by id limit 1").fetchone()
            nxt = db.execute("select * from jobs where state = 'queued' order by not_before, priority, id "
                             "limit 1").fetchone()
            return {
                "queued": counts.get("queued", 0),
                "running": counts.get("running", 0),
                "done": counts.get("done", 0),
                "failed": counts.get("failed", 0),
                "running_job": _row_job(running) if running else None,
                "next_job": _row_job(nxt) if nxt else None,
            }

    # Telegram offset

    def get_offset(self) -> int:
        with self._db() as db:
            row = db.execute("select value from kv where key = 'offset'").fetchone()
            return int(row["value"]) if row else 0

    def set_offset(self, offset: int) -> None:
        with self._db() as db:
            db.execute("insert or replace into kv (key, value) values ('offset', ?)", (str(int(offset)),))

    # reports (bot message -> Notion rows, in the order shown)

    def save_report(self, chat_id, message_id, source_url: str, entries) -> None:
        with self._db() as db:
            db.execute("insert or replace into reports (chat_id, message_id, source_url, entries, created_at) "
                       "values (?, ?, ?, ?, ?)",
                       (chat_id, message_id, source_url or "", json.dumps(list(entries)), time.time()))

    def _report(self, row) -> dict | None:
        if row is None:
            return None
        return {"chat_id": row["chat_id"], "message_id": row["message_id"], "source_url": row["source_url"],
                "entries": json.loads(row["entries"])}

    def get_report(self, chat_id, message_id) -> dict | None:
        with self._db() as db:
            return self._report(db.execute("select * from reports where chat_id = ? and message_id = ?",
                                           (chat_id, message_id)).fetchone())

    def latest_report(self, chat_id) -> dict | None:
        with self._db() as db:
            return self._report(db.execute("select * from reports where chat_id = ? "
                                           "order by created_at desc, message_id desc limit 1",
                                           (chat_id,)).fetchone())

    # small key/value settings (backlog budget, import report, summary path)

    def get_kv(self, key: str, default: str | None = None) -> str | None:
        with self._db() as db:
            row = db.execute("select value from kv where key = ?", (key,)).fetchone()
            return row["value"] if row else default

    def set_kv(self, key: str, value: str) -> None:
        with self._db() as db:
            db.execute("insert or replace into kv (key, value) values (?, ?)", (key, str(value)))

    # backlog outcomes (one row per finished backlog job, for the summary and progress)

    def record_outcome(self, post_id: str, outcome: str, detail: str = "") -> None:
        with self._db() as db:
            db.execute("insert into outcomes (post_id, outcome, detail, at) values (?, ?, ?, ?)",
                       (post_id, outcome, config.redact(detail)[:200], time.time()))

    def outcomes(self) -> list[dict]:
        with self._db() as db:
            return [dict(r) for r in db.execute("select post_id, outcome, detail, at from outcomes order by id")]

    def count_queued(self, sources=None) -> int:
        """Queued jobs (any state other than queued is not counted), optionally only some sources."""
        where, params = "", []
        if sources is not None:
            sources = list(sources)
            if not sources:
                return 0
            where = f" and source in ({','.join('?' * len(sources))})"
            params = sources
        with self._db() as db:
            return db.execute("select count(*) from jobs where state = 'queued'" + where, params).fetchone()[0]
