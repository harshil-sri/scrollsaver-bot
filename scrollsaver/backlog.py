"""Backlog import: reads the shared links of one Instagram group chat from the data export.

Usage:
    python -m scrollsaver.backlog dry-run <export.zip or folder> [--group Resources]
    python -m scrollsaver.backlog import <export.zip or folder> [--group Resources] [--daily 60] --accepted

Privacy rules:
- Only the thread folder(s) whose name matches --group are read. Other chats are never opened.
- Chat text is never sent to any AI service. Only shared links and the shared post's preview
  text (share_text, the caption) are used.
- Zip entries are read in memory and never extracted, so no path can escape the target.
- Nothing is printed except counts, dates and sender counts (no names, no message text).

What the export looks like:
- Thread folders are named "<title>_<id>" under messages/inbox/ (the title is matched on the folder name,
  so other chats are not opened to check their title).
- Each message may carry share.link, share.share_text, share.original_content_owner, and plain URLs in content.
- Meta writes UTF-8 bytes as latin-1 code points; mojibake is repaired on every string.
- timestamp_ms is milliseconds since the epoch.

Dependencies used through injected objects:
- store: a store.Store (is_processed, add_job, mark_processed, find_active).
- process_caption(post, caption) -> models.Result | None (caption-only pass, no download).
- save(result) -> None (writes the Notion rows).
"""
from __future__ import annotations

import argparse
import datetime as dt
import dataclasses
import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import sys
import time
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Iterator
from urllib.parse import urlsplit

from . import config, keys
from .models import ModelUnavailable, Post, QuotaExhausted, Result, VERIFIED

log = logging.getLogger(__name__)

DEFAULT_DAILY = 60
DEFAULT_PAUSE = 45.0        # seconds between two paced downloads
OTHER_RECHECK = 60.0        # while another downloader is running, the backlog re-checks this often
OTHER_BUSY_MINUTES = 5
CAPTION_PASS_LIMIT = 20     # model calls per import run for caption-only items (the rest go to the queue)
CAPTION_PAUSE = 15.0        # seconds between caption-only model calls
PROGRESS_EVERY = 10         # owner gets a progress line every this many finished backlog jobs
BUDGET_KEY = "backlog_budget"
RUN_KEY = "backlog_run"     # the import run: start time, dry-run report, summary path, other hosts
MAX_ENTRY_BYTES = 64 * 1024 * 1024      # one message file, uncompressed; larger is refused (zip bomb guard)
MAX_EXPORT_BYTES = 512 * 1024 * 1024    # all matched message files together
_THREAD_FILE = re.compile(r"(?:^|/)messages/inbox/([^/]+)/message_\d+\.json$")


@dataclass
class Link:
    url: str                  # cleaned address
    kind: str                 # "reel" | "post" | "share" | "other"
    post: Post | None         # set for reels, posts and share links (id is "" for share links)
    key: str                  # duplicate key: "ig:<id>" or the link key
    caption: str = ""         # shared post's preview text
    sender: str = ""          # kept only to count per sender; never printed
    timestamp: float = 0.0    # seconds since epoch, 0 if unknown


@dataclass
class DryRun:
    group: str
    threads: int = 0
    links: int = 0
    reels: int = 0
    posts: int = 0
    shares: int = 0
    other: int = 0
    repeats: int = 0               # extra copies of the same post inside the export
    already_processed: int = 0     # already done by the bot
    to_process: int = 0            # unique reels, posts and shares not yet processed
    expected_days: int = 0
    daily: int = DEFAULT_DAILY
    first: str = ""                # YYYY-MM-DD of the oldest link
    last: str = ""                 # YYYY-MM-DD of the newest link
    per_sender: list[int] = field(default_factory=list)  # message counts, senders unnamed

    def lines(self) -> list[str]:
        return [
            f"group: {self.group}  (matched threads: {self.threads})",
            f"links: {self.links}  reels: {self.reels}  posts: {self.posts}  shares: {self.shares}  other: {self.other}",
            f"repeats in export: {self.repeats}  already processed: {self.already_processed}",
            f"to process: {self.to_process}  expected days at {self.daily}/day: {self.expected_days}",
            f"date range: {self.first or '-'} to {self.last or '-'}",
            "senders (links per sender): " + (", ".join(str(n) for n in self.per_sender) or "-"),
        ]


# ---------------------------------------------------------------- reading the export

def _fix_mojibake(text: str) -> str:
    """Meta stores UTF-8 bytes as latin-1 code points. Undo that when it round-trips."""
    try:
        return text.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return text


def _fix_tree(value):
    if isinstance(value, str):
        return _fix_mojibake(value)
    if isinstance(value, list):
        return [_fix_tree(v) for v in value]
    if isinstance(value, dict):
        return {k: _fix_tree(v) for k, v in value.items()}
    return value


def _safe_name(name: str) -> bool:
    parts = name.replace("\\", "/").split("/")
    return not (name.startswith("/") or ".." in parts or re.match(r"^[A-Za-z]:", name))


def _norm(text: str) -> str:
    """Letters and digits only, lower case: 'My Resources' and 'myresources' compare equal."""
    return "".join(c for c in text.casefold() if c.isalnum())


def _thread_matches(folder: str, group: str) -> bool:
    """Match on the folder name ("<title>_<id>") so other chats are never opened.
    Instagram drops spaces and punctuation from folder names, hence the normalisation."""
    wanted = _norm(group)
    return bool(wanted) and (_norm(folder) == wanted or _norm(folder.rsplit("_", 1)[0]) == wanted)


def iter_thread_files(export: Path | str, group: str) -> Iterator[tuple[str, str, bytes]]:
    """Yield (thread folder, file name, bytes) for message files of the matching threads only."""
    export = Path(export)
    if export.is_file() and zipfile.is_zipfile(export):
        total = 0
        with zipfile.ZipFile(export) as archive:
            for info in archive.infolist():
                if info.is_dir() or not _safe_name(info.filename):
                    continue
                match = _THREAD_FILE.search(info.filename)
                if not (match and _thread_matches(match.group(1), group)):
                    continue
                # The declared size can lie, so the read itself is capped too.
                if info.file_size > MAX_ENTRY_BYTES:
                    raise ValueError("export entry is larger than the limit; refusing to read it")
                with archive.open(info) as handle:
                    payload = handle.read(MAX_ENTRY_BYTES + 1)
                if len(payload) > MAX_ENTRY_BYTES:
                    raise ValueError("export entry is larger than the limit; refusing to read it")
                total += len(payload)
                if total > MAX_EXPORT_BYTES:
                    raise ValueError("export is larger than the limit; refusing to read it")
                yield match.group(1), info.filename, payload
        return
    if export.is_dir():
        for path in sorted(export.rglob("message_*.json")):
            rel = path.relative_to(export).as_posix()
            match = _THREAD_FILE.search(rel)
            if match and _thread_matches(match.group(1), group):
                yield match.group(1), rel, path.read_bytes()
        return
    raise FileNotFoundError("export must be a zip file or an extracted folder")


def _instagram_share(url: str) -> bool:
    parts = urlsplit(url)
    host = parts.netloc.lower().removeprefix("www.")
    return host in ("instagram.com", "instagr.am") and parts.path.startswith("/share/")


def _make_link(raw_url: str, caption: str, sender: str, timestamp: float) -> Link | None:
    url = keys.clean_url(raw_url)
    if not url:
        return None
    post = keys.instagram_post(url)
    if post is not None:
        return Link(url, post.kind, post, f"ig:{post.id}", caption, sender, timestamp)
    if _instagram_share(url):
        # Redirect links have no post id yet. A stable hash of the address keeps each one unique.
        share_id = "share-" + hashlib.sha1(url.encode("utf-8")).hexdigest()[:12]
        return Link(url, "share", Post(id=share_id, url=url, kind="reel"), f"share:{url}", caption, sender, timestamp)
    return Link(url, "other", None, keys.link_key(url) or f"other:{url}", caption, sender, timestamp)


def parse_messages(payload: bytes) -> list[Link]:
    """Extract shared links from one message_N.json file. Message text is not kept."""
    try:
        data = _fix_tree(json.loads(payload.decode("utf-8")))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return []
    links: list[Link] = []
    for message in data.get("messages", []) if isinstance(data, dict) else []:
        if not isinstance(message, dict):
            continue
        sender = str(message.get("sender_name") or "")
        stamp = float(message.get("timestamp_ms") or 0) / 1000.0
        share = message.get("share") if isinstance(message.get("share"), dict) else {}
        caption = str(share.get("share_text") or "").strip()
        found: list[str] = []
        if share.get("link"):
            found.append(str(share["link"]))
        if isinstance(message.get("content"), str):
            found.extend(keys.find_urls(message["content"]))
        # URLs inside share_text are the shared post's own caption text, not shared links: not queued.
        seen_here: set[str] = set()
        for raw in found:
            link = _make_link(raw, caption, sender, stamp)
            if link and link.url not in seen_here:
                seen_here.add(link.url)
                links.append(link)
    return links


def read_links(export: Path | str, group: str = "Resources") -> tuple[list[Link], int]:
    """Return (links, number of matched threads). Links are newest first."""
    links: list[Link] = []
    threads: set[str] = set()
    for folder, _name, payload in iter_thread_files(export, group):
        threads.add(folder)
        links.extend(parse_messages(payload))
    links.sort(key=lambda link: link.timestamp, reverse=True)
    return links, len(threads)


# ---------------------------------------------------------------- dry run

def _day(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).date().isoformat() if ts else ""


def dry_run(links: list[Link], threads: int, group: str, store=None, daily: int = DEFAULT_DAILY,
            cache: dict | None = None) -> DryRun:
    """Count only. Writes nothing (share links are resolved with plain GETs, which change nothing)."""
    report = DryRun(group=group, threads=threads, daily=daily, links=len(links))
    counts = Counter(link.key for link in links)
    seen_ids: set[str] = set()
    senders = Counter(link.sender for link in links if link.sender)
    report.per_sender = sorted(senders.values(), reverse=True)
    for link in links:
        if link.kind == "reel":
            report.reels += 1
        elif link.kind == "post":
            report.posts += 1
        elif link.kind == "share":
            report.shares += 1
        else:
            report.other += 1
    report.repeats = sum(count - 1 for key, count in counts.items() if key.startswith(("ig:", "share:")))
    stamps = [link.timestamp for link in links if link.timestamp]
    if stamps:
        report.first, report.last = _day(min(stamps)), _day(max(stamps))
    for link in links:
        if link.kind == "other" or link.post is None:
            continue
        # With a cache (import) share links are resolved, so two shares of one reel count once.
        # Without one (dry-run command) nothing is fetched from Instagram: shares count by their own address.
        if cache is None:
            post_id = link.post.id if link.kind != "share" else link.key
        else:
            post_id = _queue_fields(link, cache)[0]
        if post_id in seen_ids:
            continue
        seen_ids.add(post_id)
        if store and store.is_processed(post_id):
            report.already_processed += 1
        else:
            report.to_process += 1
    report.expected_days = math.ceil(report.to_process / daily) if daily > 0 and report.to_process else 0
    return report


# ---------------------------------------------------------------- queueing

def pending_links(links: list[Link], store, cache: dict | None = None) -> list[Link]:
    """Unique reels, posts and shares, newest first, that are not processed yet.
    Duplicates are found on the real post id (a share link is resolved first), so a share of an
    already processed reel is not queued again. Other (non-Instagram) links are listed in the summary only."""
    cache = {} if cache is None else cache
    out: list[Link] = []
    seen: set[str] = set()
    for link in links:
        if link.kind == "other" or link.post is None:
            continue
        post_id, _url, _kind = _queue_fields(link, cache)
        if post_id in seen:
            continue
        seen.add(post_id)
        if store.is_processed(post_id):
            continue
        out.append(link)
    return out


def caption_pass(links: list[Link], store, process_caption: Callable[[Post, str], Result | None],
                 save: Callable[[Result], None], *, limit: int = CAPTION_PASS_LIMIT,
                 pause: float = CAPTION_PAUSE, sleep: Callable[[float], None] = time.sleep,
                 ) -> tuple[list[str], list[Link]]:
    """Save items whose caption already names all resources (all verified, no download).
    Model calls are paced (pause), capped (limit per run) and stop at the first quota or model error,
    so one import cannot use up the free quota. Everything not handled stays in the returned list
    and is queued as usual. Returns (post ids done, links still needing the full pipeline)."""
    done: list[str] = []
    remaining: list[Link] = []
    calls = 0
    stopped = False
    for link in links:
        # Share links have no post id until resolved, and a job already queued or running is left to its worker.
        if (stopped or not link.caption or link.post is None or not link.post.id or link.kind == "share"
                or store.find_active(link.post.id)):
            remaining.append(link)
            continue
        if calls >= limit:
            remaining.append(link)
            continue
        if calls:
            sleep(pause)
        calls += 1
        try:
            result = process_caption(link.post, link.caption)
            if result and result.items and all(item.status == VERIFIED for item in result.items):
                save(result)
                store.mark_processed(link.post.id, "backlog")
                store.record_outcome(link.post.id, "saved", "caption pass")
                done.append(link.post.id)
                continue
        except (QuotaExhausted, ModelUnavailable):
            stopped = True  # the free models are out: queue this and the rest for later
        except Exception as e:  # noqa: BLE001 - one bad caption must not stop the import
            log.warning("caption pass skipped one item: %s", type(e).__name__)
        remaining.append(link)
    return done, remaining


def enqueue(links: list[Link], store, *, cache: dict | None = None) -> int:
    """Queue links newest first with source "backlog". Returns the number actually added.
    Jobs are due at once: the daily cap and the pause are enforced when the worker starts each job
    (see DailyBudget and pacing), so the queue never holds a second, conflicting schedule.
    The store makes add_job idempotent per post_id, so running import again adds nothing."""
    cache = {} if cache is None else cache
    count = 0
    seen: set[str] = set()
    for link in links:
        if link.kind == "other" or link.post is None:
            continue
        post_id, url, kind = _queue_fields(link, cache)
        if post_id in seen:  # two share links to one reel: queue it once
            continue
        seen.add(post_id)
        if store.is_processed(post_id):  # a share link can resolve to a post that is already done
            continue
        if store.add_job(post_id, url=url, kind=kind, chat_id=None, source="backlog", not_before=0.0) is not None:
            count += 1
    return count


def _queue_fields(link: Link, cache: dict | None = None) -> tuple[str, str, str]:
    """(post id, address, kind) for add_job. A share link is resolved to its real post first, so it
    gets the same post id as the reel and the duplicate check works. Kind is always reel, post or upload.
    Results are cached per share address, so each share is resolved at most once per run."""
    if link.kind != "share":
        return link.post.id, link.post.url, link.post.kind
    if cache is not None and link.url in cache:
        return cache[link.url]
    try:
        post = keys.instagram_post(_download().resolve_share(link.url))
    except Exception:  # noqa: BLE001 - an unresolved share is still queued under its own id
        post = None
    fields = (link.post.id, link.url, "reel") if post is None else (post.id, post.url, post.kind)
    if cache is not None:
        cache[link.url] = fields
    return fields


def already_done(store, job: dict) -> bool:
    """True when a queued paced job is not needed any more: its post was processed since it was queued,
    or it is an unresolved share whose real post was processed. Checked before a download is used up."""
    post_id = job["post_id"]
    if store.is_processed(post_id):
        return True
    if job.get("kind") == "upload" or not post_id.startswith("share-"):
        return False
    try:
        post = keys.instagram_post(_download().resolve_share(job["url"]))
    except Exception:  # noqa: BLE001 - if resolving fails, the job runs as queued
        return False
    return post is not None and store.is_processed(post.id)


def _download():
    from . import download
    return download


# ---------------------------------------------------------------- pacing

class DailyBudget:
    """Paced downloads per local day (backlog jobs). Kept in the state DB, so a restart
    does not reset it. Only a download that actually starts is counted (take)."""

    def __init__(self, store, now: Callable[[], float] = time.time):
        self.store = store
        self.now = now

    def _today(self) -> str:
        return dt.datetime.fromtimestamp(self.now()).date().isoformat()

    def _load(self) -> dict:
        raw = self.store.get_kv(BUDGET_KEY)
        try:
            data = json.loads(raw) if raw else {}
            if not isinstance(data, dict):
                raise ValueError("budget is not an object")
        except ValueError:
            # Unreadable state fails closed: today's cap counts as used up.
            return {"date": self._today(), "count": self._load_cap()}
        if data.get("date") != self._today():
            data = {**data, "date": self._today(), "count": 0}
        return data

    def _save(self, data: dict) -> None:
        self.store.set_kv(BUDGET_KEY, json.dumps(data))

    @property
    def daily(self) -> int:
        """The cap: the value chosen by the last import (--daily), else DEFAULT_DAILY."""
        return int(self._load_cap())

    def _load_cap(self) -> int:
        raw = self.store.get_kv(BUDGET_KEY)
        try:
            cap = json.loads(raw).get("daily") if raw else None
        except (ValueError, AttributeError):
            cap = None
        return cap if isinstance(cap, int) and cap >= 1 else DEFAULT_DAILY

    def set_daily(self, daily: int) -> None:
        if daily < 1:
            raise ValueError("daily must be at least 1")
        data = self._load()
        data["daily"] = int(daily)
        self._save(data)

    def remaining(self) -> int:
        return max(0, self.daily - int(self._load().get("count", 0)))

    def last_start(self) -> float:
        return float(self._load().get("last_start", 0.0))

    def take(self) -> bool:
        """Use one download from today's budget and start the pause. False when the day's cap is reached."""
        data = self._load()
        if int(data.get("count", 0)) >= self.daily:
            return False
        data["count"] = int(data.get("count", 0)) + 1
        data["last_start"] = self.now()
        self._save(data)
        return True


def other_downloader_busy(inbox: Path | None = None, minutes: float = OTHER_BUSY_MINUTES,
                          now: float | None = None) -> bool:
    """Read-only: True when another downloader wrote a file recently. It keeps one folder per reel
    (inbox/<reel>/video.mp4), so the inbox itself and its folders are checked, nothing deeper."""
    inbox = Path(inbox or config.OTHER_DOWNLOADS_DIR)
    if not inbox.is_dir():
        return False
    cutoff = (time.time() if now is None else now) - minutes * 60
    try:
        for dirpath, dirnames, filenames in os.walk(inbox):
            if len(Path(dirpath).relative_to(inbox).parts) >= 1:
                dirnames[:] = []  # one level of reel folders is enough
            for name in filenames:
                if os.stat(os.path.join(dirpath, name)).st_mtime >= cutoff:
                    return True
    except OSError:
        return False
    return False


def _next_midnight(ts: float) -> float:
    day = dt.datetime.fromtimestamp(ts).replace(hour=0, minute=0, second=0, microsecond=0)
    return (day + dt.timedelta(days=1)).timestamp()


HOLD_KEY = "backlog_hold_until"


def held_until(store) -> float:
    try:
        return float(store.get_kv(HOLD_KEY) or 0)
    except (TypeError, ValueError):
        return 0.0


def hold(store, until: float) -> None:
    """Stop backlog downloads until this time (unix seconds)."""
    store.set_kv(HOLD_KEY, str(max(until, held_until(store))))


def pacing(budget: DailyBudget, inbox: Path | None = None, *, now: float,
           pause: float = DEFAULT_PAUSE) -> tuple[str, float]:
    """Why a paced download may not start yet, and when to look again. ("", 0.0) means it may start now.
    Checked by the worker before it takes a paced job; chat jobs never call this."""
    held = held_until(budget.store)
    if now < held:
        return "no free model is answering", held     # a download now would only be thrown away
    if budget.remaining() <= 0:
        return f"daily cap of {budget.daily} downloads reached", _next_midnight(now)
    last = budget.last_start()
    if last and now - last < pause:
        return "pause between downloads", last + pause
    if other_downloader_busy(inbox, now=now):
        return "another downloader is running", now + OTHER_RECHECK
    return "", 0.0


# ---------------------------------------------------------------- summary

def write_summary(path: Path, report: DryRun, outcomes: Iterable[tuple[str, str, str]],
                  still_queued: int | None = None) -> Path:
    """outcomes: (post id, outcome, short detail). Outcome "skipped" lists memes and non-resources."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = list(outcomes)
    counts = Counter(outcome for _, outcome, _ in rows if outcome != "other")
    lines = ["# Backlog summary", "", *report.lines(), "", "## Outcomes"]
    lines += [f"- {name}: {n}" for name, n in sorted(counts.items())] or ["- none yet"]
    if still_queued is not None:
        lines.append(f"- still queued: {still_queued}")
    skipped = [(pid, detail) for pid, outcome, detail in rows if outcome == "skipped"]
    lines += ["", "## Skipped (memes and non-resources)"]
    lines += [f"- {pid}: {detail}" for pid, detail in skipped] or ["- none"]
    others = [detail for _, outcome, detail in rows if outcome == "other"]
    lines += ["", "## Other links in the chat (not Instagram posts, not queued; host names only)"]
    lines += [f"- {host}" for host in others] or ["- none"]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def start_run(store, report: DryRun, others: list[str], summary: Path) -> None:
    """Remember the import run so the running worker can keep the summary file up to date."""
    run = {"started": time.time(), "report": dataclasses.asdict(report), "others": others, "summary": str(summary)}
    store.set_kv(RUN_KEY, json.dumps(run))


def run_progress(store) -> dict | None:
    """Counts for the current import run: done (by outcome), queued. None when no run was started."""
    raw = store.get_kv(RUN_KEY)
    if not raw:
        return None
    started = json.loads(raw)["started"]
    counts = Counter(r["outcome"] for r in store.outcomes() if r["at"] >= started and r["outcome"] != "other")
    return {**counts, "done": sum(counts.values()), "queued": store.count_queued(("backlog",))}


def write_run_summary(store) -> Path | None:
    """Rewrite the summary of the current import run from the outcomes so far. None when there is no run."""
    raw = store.get_kv(RUN_KEY)
    if not raw:
        return None
    run = json.loads(raw)
    report = DryRun(**run["report"])
    rows = [(r["post_id"], r["outcome"], r["detail"]) for r in store.outcomes() if r["at"] >= run["started"]]
    rows += [("", "other", host) for host in run.get("others", [])]
    return write_summary(Path(run["summary"]), report, rows, still_queued=store.count_queued(("backlog",)))


# ---------------------------------------------------------------- CLI

def _export_args(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("export", help="Instagram export: zip file or extracted folder")
    sub.add_argument("--group", default="Resources", help="thread title to read (default Resources)")
    sub.add_argument("--daily", type=int, default=DEFAULT_DAILY, help="downloads per day (default 60)")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="scrollsaver.backlog")
    subs = parser.add_subparsers(dest="command", required=True)
    _export_args(subs.add_parser("dry-run", help="count links, write nothing"))
    imp = subs.add_parser("import", help="queue the backlog (after the dry run was accepted)")
    _export_args(imp)
    imp.add_argument("--accepted", action="store_true", help="confirms the dry-run numbers were seen")
    args = parser.parse_args(argv)

    links, threads = read_links(args.export, args.group)
    if args.command == "dry-run":
        store = read_only_store()
        report = dry_run(links, threads, args.group, store, args.daily)
        print("\n".join(report.lines()))
        return 0
    if not args.accepted:
        print("Run dry-run first, then import with --accepted.", file=sys.stderr)
        return 2
    if threads != 1:
        print(f"The group matches {threads} thread(s); import needs exactly one. Check --group.", file=sys.stderr)
        return 2
    if args.daily < 1:
        print("--daily must be at least 1.", file=sys.stderr)
        return 2
    store = _require_store()
    cache: dict = {}  # each share link is resolved once for the whole import
    report = dry_run(links, threads, args.group, store, args.daily, cache=cache)
    print("\n".join(report.lines()))
    # The worker enforces the daily cap and the pause, so the cap chosen here is stored for it.
    DailyBudget(store).set_daily(args.daily)
    others = sorted({urlsplit(link.url).netloc.removeprefix("www.") for link in links if link.kind == "other"})
    summary = config.STATE_DIR / f"backlog-summary-{dt.date.today().isoformat()}.md"
    start_run(store, report, others, summary)
    write_run_summary(store)  # the summary file exists from the start and is rewritten as jobs finish
    process_caption, save_result = _caption_deps()
    done_ids, remaining = caption_pass(pending_links(links, store, cache), store, process_caption, save_result)
    queued = enqueue(remaining, store, cache=cache)
    from . import direct, notion, verify
    directly = direct.import_links([link for link in links if link.kind == "other"], store, notion.save,
                                   verify.install_command)
    print(f"direct (non-Instagram) links saved: {directly}")
    write_run_summary(store)
    print(f"caption pass saved: {len(done_ids)}  queued: {queued}  summary: {summary}")
    print(f"The bot works through the queue: at most {args.daily} downloads a day, a pause between them.")
    return 0


def _caption_deps():
    try:
        from . import notion, pipeline
    except ImportError as exc:
        raise SystemExit("pipeline and notion modules could not be loaded") from exc

    def save_result(result: Result) -> None:
        notion.save(result.items, result.post.url)

    return pipeline.process_caption, save_result


def read_only_store():
    """For dry runs: read processed posts from the existing state DB, read only. Never creates it."""
    path = Path(config.DB_PATH)
    if not path.is_file():
        return _NoStore()
    return _ReadOnlyStore(path)


class _ReadOnlyStore:
    """Opens the state DB with mode=ro, so a dry run cannot create or change it."""

    def __init__(self, path: Path):
        self._conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)

    def is_processed(self, post_id: str) -> bool:
        try:
            return self._conn.execute("select 1 from processed where post_id = ?", (post_id,)).fetchone() is not None
        except sqlite3.OperationalError:  # no processed table yet
            return False


def _require_store():
    try:
        from .store import Store
    except ImportError as exc:
        raise SystemExit("store module could not be loaded") from exc
    return Store()


class _NoStore:
    """Used for dry runs when the store is not available: nothing is known to be processed."""

    def is_processed(self, post_id: str) -> bool:
        return False


if __name__ == "__main__":
    raise SystemExit(main())
