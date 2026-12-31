"""Scroll Saver Telegram bot: takes links and files from the owner, queues jobs, reports results.

Run:  .venv\\Scripts\\python.exe -m scrollsaver.bot
Long polling over HTTPS with requests only: no webhook, no open port.
Token: user env var (config.TELEGRAM_TOKEN_VAR). It is never logged, and request errors are
reduced to their type name because the token is part of every request address.

Public API:
    Telegram(token, session=None): call(method, http_timeout=..., **params), download(file_id, dest)
    Bot(telegram, store, owner_id, notion=None, pipeline=None, clock=time.time, budget=None):
        handle_update(update), poll_once(), worker_once() -> bool, run_forever(), worker_loop()
        worker_once paces backlog jobs (backlog.pacing); chat jobs are never paced.
    load_owner() -> int, format_report(report, items), split_text(text)
Exit codes (read by scripts/start.ps1): EXIT_NO_TOKEN 3, EXIT_NO_OWNER 4, EXIT_LOCKED 5.
"""
import hashlib
import importlib
import logging
import re
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import requests

from . import app, backlog, config, keys
from .models import TODO
from .store import Store

API = "https://api.telegram.org"
MAX_FILE_BYTES = 20 * 1024 * 1024       # Telegram will not hand bots bigger files
ALBUM_WAIT = 3.0                        # seconds to collect the rest of an album
# Telegram's 4096 limit counts UTF-16 units; one Python character is at most 2 units, so 2000 chars is always safe.
REPORT_LIMIT = 2000
POLL_TIMEOUT = 50
IDLE_SECONDS = 2
HELP = ("Send an Instagram reel or post link (several are fine), a video, or screenshots.\n"
        "Commands (reply to a report, or they act on the latest one):\n"
        "remove N: delete entry N from Notion\n"
        "fix N <link>: set the link of entry N\n"
        "Reply to a report with a link to complete a to-do.\n"
        "status: queue length and what it is waiting for\n"
        "analyse <link or text>: read it, explain it and save it (custom <link> works too)")
IMAGE_VIDEO_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".mp4", ".mov", ".webm", ".mkv"}
ONLY_FILES = "Only videos, photos and image files can be sent here."
TOO_BIG = "Telegram will not hand bots files over 20 MB. Send the link instead."
PACED_SOURCES = ("backlog",)  # bulk jobs: daily cap, pause, and wait for another downloader
# Exit codes the scheduled task (scripts/start.ps1) reads: these mean "fix the setup", so it stops instead of retrying.
EXIT_NO_TOKEN = 3
EXIT_NO_OWNER = 4
EXIT_LOCKED = 5

log = logging.getLogger(__name__)


class TelegramError(Exception):
    pass


class Conflict(TelegramError):
    """HTTP 409: another copy of the bot is polling."""


def _module(name: str):
    return importlib.import_module(f"{__package__}.{name}")


class Telegram:
    def __init__(self, token: str, session=None):
        self._token = token
        self._session = session or requests.Session()

    def call(self, method: str, http_timeout: float = POLL_TIMEOUT + 15, **params):
        try:
            resp = self._session.post(f"{API}/bot{self._token}/{method}", json=params, timeout=http_timeout)
        except requests.RequestException as e:
            raise TelegramError(f"{method}: network error ({type(e).__name__})") from None
        try:
            data = resp.json()
        except ValueError:
            data = {}
        if resp.status_code == 409:
            raise Conflict(f"{method}: another poller is running")
        if not isinstance(data, dict) or not data.get("ok"):
            description = data.get("description") if isinstance(data, dict) else None
            raise TelegramError(f"{method}: {description or resp.status_code}")
        return data["result"]

    def download(self, file_id: str, dest: Path) -> Path:
        info = self.call("getFile", file_id=file_id)
        try:
            with self._session.get(f"{API}/file/bot{self._token}/{info['file_path']}", timeout=120,
                                   stream=True) as resp:
                resp.raise_for_status()
                with Path(dest).open("wb") as f:
                    for chunk in resp.iter_content(65536):
                        f.write(chunk)
        except requests.RequestException as e:
            raise TelegramError(f"file download: network error ({type(e).__name__})") from None
        return Path(dest)


def load_owner() -> int:
    """The owner's Telegram id. Copied once from the environment if missing; refuses to start without one."""
    if not config.OWNER_FILE.exists():
        owner_id = config.secret(config.OWNER_ID_VAR)
        if not owner_id:
            raise SystemExit(f"No owner id: set {config.OWNER_ID_VAR} to your numeric Telegram id.")
        if not owner_id.isdigit():  # checked before it is saved, so a wrong value can simply be corrected
            raise SystemExit(f"{config.OWNER_ID_VAR} must be a numeric Telegram id.")
        config.OWNER_FILE.parent.mkdir(parents=True, exist_ok=True)
        config.OWNER_FILE.write_text(owner_id + "\n", encoding="utf-8")
    owner = config.OWNER_FILE.read_text(encoding="utf-8").strip()
    if not owner.isdigit():
        raise SystemExit(f"{config.OWNER_FILE} does not hold a numeric Telegram id. Delete it and start again.")
    return int(owner)


def clean_link(text: str) -> str | None:
    link = keys.clean_url(text or "")
    host = urlsplit(link).netloc
    return link if "." in host else None  # "hello" or "javascript:alert(1)" are not links


def split_text(text: str, limit: int = REPORT_LIMIT) -> list[str]:
    chunks, current = [], ""
    for line in text.split("\n"):
        while len(line) > limit:
            chunks.append(line[:limit])
            line = line[limit:]
        if current and len(current) + len(line) + 1 > limit:
            chunks.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line
    if current:
        chunks.append(current)
    return chunks


def format_report(report, items=None) -> str:
    types = {name_key_of(it.name): it.type for it in (items if items is not None else report.items)}
    lines = [report.analysis, ""] if report.analysis else []
    if report.saved:
        lines.append(f"Saved {len(report.saved)} item(s):")
    elif report.analysis:
        lines.append("Nothing saved: it names no resource.")
    elif report.skip_reason:
        lines.append(f"No resource in this post: {report.skip_reason}")
    else:
        lines.append("Nothing saved from this post: no resource was found in it.")
    for i, s in enumerate(report.saved, 1):
        kind = types.get(name_key_of(s.name), "")
        extra = " (already saved)" if s.action == "merged" else ""
        lines.append(f"{i}. {s.name} | {kind} | {s.status} | {s.link or 'no link'}{extra}")
    if any(s.status == TODO for s in report.saved):
        lines.append("To-do: reply to this message with the link to complete it.")
    for w in report.warnings:
        lines.append(f"Note: {w}")
    if report.saved:
        lines.append("Commands (reply here): remove N, fix N <link>")
    return "\n".join(lines)


def name_key_of(name: str) -> str:
    return keys.name_key(name)


def file_spec(msg: dict):
    """(file_id, size, suffix) for a photo, video, animation or image/video document; else None."""
    if msg.get("photo"):
        best = max(msg["photo"], key=lambda p: p.get("file_size", 0))
        return best["file_id"], best.get("file_size", 0), ".jpg"
    for key, default in (("video", ".mp4"), ("animation", ".mp4")):
        if msg.get(key):
            media = msg[key]
            return media["file_id"], media.get("file_size", 0), _suffix(media.get("file_name"), default)
    doc = msg.get("document")
    if doc:
        mime = doc.get("mime_type", "")
        suffix = Path(doc.get("file_name") or "").suffix.lower()
        if mime.startswith("image/"):
            return doc["file_id"], doc.get("file_size", 0), _suffix(doc.get("file_name"), ".jpg")
        if mime.startswith("video/"):
            return doc["file_id"], doc.get("file_size", 0), _suffix(doc.get("file_name"), ".mp4")
        if suffix in IMAGE_VIDEO_SUFFIXES:
            return doc["file_id"], doc.get("file_size", 0), suffix
    return None


def _suffix(file_name, default):
    suffix = Path(file_name or "").suffix.lower()
    return suffix if suffix in IMAGE_VIDEO_SUFFIXES else default


class Bot:
    def __init__(self, telegram, store: Store, owner_id: int, *, notion=None, pipeline=None,
                 clock=time.time, budget=None):
        self.tg = telegram
        self.store = store
        self.owner_id = int(owner_id)
        self._notion = notion
        self._pipeline = pipeline
        self.clock = clock
        self.budget = budget or backlog.DailyBudget(store, now=clock)
        self._cap_notice_day = ""  # the owner hears once a day when the backlog hits its daily cap

    def notion(self):
        return self._notion or _module("notion")

    def pipeline(self):
        return self._pipeline or _module("pipeline")

    # receiving

    def poll_once(self) -> int:
        updates = self.tg.call("getUpdates", offset=self.store.get_offset(), timeout=POLL_TIMEOUT,
                               allowed_updates=["message"])
        for update in updates:
            self.handle_update(update)
            # saved only after the message is stored (or deliberately dropped), so nothing is lost on a crash
            self.store.set_offset(update["update_id"] + 1)
        return len(updates)

    def handle_update(self, update: dict) -> None:
        msg = update.get("message")
        if not msg:
            return
        chat = msg.get("chat") or {}
        sender = msg.get("from") or {}
        if chat.get("type") != "private" or sender.get("id") != self.owner_id:
            return  # other users and group chats are ignored silently
        try:
            self.handle_message(msg)
        except Exception as e:  # noqa: BLE001 - tell the owner, keep polling
            log.warning("message not handled: %s", config.redact(f"{type(e).__name__}: {e}"))
            self.send(chat["id"], "Could not handle that message. Send it again.")

    def handle_message(self, msg: dict) -> None:
        chat_id = msg["chat"]["id"]
        if any(k in msg for k in ("photo", "video", "document", "animation")):
            return self.handle_files(msg)
        text = (msg.get("text") or msg.get("caption") or "").strip()
        reply_to = (msg.get("reply_to_message") or {}).get("message_id")
        if text:
            self.handle_text(chat_id, text, reply_to)

    def handle_text(self, chat_id, text: str, reply_to) -> None:
        rest = _module("analyze").parse_command(text)
        if rest is not None:
            return self.queue_analysis(chat_id, rest)
        m = re.fullmatch(r"remove\s+(\d+)", text, re.I)
        if m:
            return self.cmd_remove(chat_id, reply_to, int(m.group(1)))
        m = re.fullmatch(r"fix\s+(\d+)\s+(\S+)", text, re.I)
        if m:
            return self.cmd_fix(chat_id, reply_to, int(m.group(1)), m.group(2))
        word = text.lower()
        if word == "status":
            return self.cmd_status(chat_id)
        if word in ("help", "/help", "/start"):
            return self.send(chat_id, HELP)
        posts = _module("download").parse_links(text)
        if posts:
            return self.queue_posts(chat_id, posts)
        urls = keys.find_urls(text)
        if urls and reply_to and self.complete_todo(chat_id, reply_to, urls[0]):
            return
        if urls:
            return self.send(chat_id, "A link that is not from Instagram needs the command in front: "
                                      "analyse <link>")
        self.send(chat_id, "Send an Instagram link, a video or screenshots. Send help for commands.")

    def queue_posts(self, chat_id, posts) -> None:
        queued = done = busy = 0
        for post in posts:
            if self.store.is_processed(post.id):
                done += 1
            elif self.store.add_job(post.id, url=post.url, kind=post.kind, chat_id=chat_id, source="chat") is None:
                busy += 1
            else:
                queued += 1
        parts = []
        if queued:
            parts.append(f"Queued {queued}.")
        if done:
            parts.append(f"Already saved {done}.")
        if busy:
            parts.append(f"Already in the queue: {busy}.")
        self.send(chat_id, " ".join(parts))

    def queue_analysis(self, chat_id, rest: str) -> None:
        """The analyse command: one job per link, or one for the whole text when it has no link."""
        analyze = _module("analyze")
        if not rest:
            return self.send(chat_id, analyze.USAGE)
        posts = _module("download").parse_links(rest)
        if posts:
            self.queue_posts(chat_id, posts)
        found = keys.find_urls(rest)
        links = list(dict.fromkeys(analyze.canonical(u) for u in found if not keys.instagram_post(u)))
        if not links and posts:
            return
        words = rest
        for url in found:
            words = words.replace(url, " ")
        words = " ".join(words.split()) if links else rest
        queued = busy = 0
        for url in links or [""]:
            key = keys.link_key(url) if url else words
            post_id = "link-" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]
            job = self.store.add_job(post_id, url=url, kind="link", chat_id=chat_id, source="chat",
                                     caption=words)
            queued, busy = queued + (job is not None), busy + (job is None)
        parts = [f"Analysing {queued}."] if queued else []
        if busy:
            parts.append(f"Already in the queue: {busy}.")
        self.send(chat_id, " ".join(parts))

    def handle_files(self, msg: dict) -> None:
        chat_id = msg["chat"]["id"]
        caption = (msg.get("caption") or "").strip()
        # An Instagram link in the caption of a photo or video is queued like a link sent on its own.
        posts = _module("download").parse_links(caption) if caption else []
        spec = file_spec(msg)
        if posts:
            self.queue_posts(chat_id, posts)
        if spec is None:
            return None if posts else self.send(chat_id, ONLY_FILES)
        file_id, size, suffix = spec
        if size and size > MAX_FILE_BYTES:
            return self.send(chat_id, TOO_BIG)
        group = msg.get("media_group_id")
        key = f"{chat_id}:group:{group}" if group else f"{chat_id}:{msg['message_id']}"
        post_id = "upload-" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]
        if not group and self.store.is_processed(post_id):
            return self.send(chat_id, "Already saved.")
        if group and (self.store.is_processed(post_id) or _running(self.store.find_active(post_id))):
            # The album is already processed or running, so this late photo gets its own job (never dropped).
            late_key = f"{key}:{msg['message_id']}"
            post_id = "upload-" + hashlib.sha1(late_key.encode("utf-8")).hexdigest()[:16]
        dest_dir = Path(config.WORK_DIR) / "incoming" / post_id
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / f"{msg['message_id']}{suffix}"
        self.tg.download(file_id, dest)
        wait = time.time() + ALBUM_WAIT if group else 0.0

        active = self.store.find_active(post_id)
        if active and active["state"] == "queued" and self.store.append_files(
                active["id"], [dest], caption=caption, not_before=wait):
            return  # later photo of an album: silent, the first one already said "Got it"
        job_id = self.store.add_job(post_id, kind="upload", chat_id=chat_id, source="chat", files=[dest],
                                    caption=caption, not_before=wait)
        if job_id is None:
            dest.unlink(missing_ok=True)
            return self.send(chat_id, "This is already being processed.")
        self.send(chat_id, "Got it. Working on it.")

    # commands

    def _entry(self, chat_id, reply_to, n: int):
        report = self.store.get_report(chat_id, reply_to) if reply_to else self.store.latest_report(chat_id)
        if not report:
            self.send(chat_id, "No recent report to act on. Reply to a report message.")
            return None
        entries = report["entries"]
        if not 1 <= n <= len(entries) or not entries[n - 1].get("page_id"):
            self.send(chat_id, f"No entry {n} in that report.")
            return None
        # The report's reel address goes with the entry, so "remove N" drops only this reel's source.
        return {**entries[n - 1], "source_url": report.get("source_url") or ""}

    def cmd_remove(self, chat_id, reply_to, n: int) -> None:
        entry = self._entry(chat_id, reply_to, n)
        if entry is None:
            return
        try:
            self.notion().remove(entry["page_id"], entry["source_url"])
        except Exception as e:  # noqa: BLE001
            return self.send(chat_id, f"Could not remove {n}: {config.redact(e)}")
        self.send(chat_id, f"Removed {n}: {entry['name']}")

    def cmd_fix(self, chat_id, reply_to, n: int, raw_link: str) -> None:
        link = clean_link(raw_link)
        if link is None:
            return self.send(chat_id, "That is not a link.")
        entry = self._entry(chat_id, reply_to, n)
        if entry is None:
            return
        try:
            self.notion().fix_link(entry["page_id"], link)
        except Exception as e:  # noqa: BLE001
            return self.send(chat_id, f"Could not fix {n}: {config.redact(e)}")
        self.send(chat_id, f"Fixed {n}: {entry['name']} -> {link}")

    def complete_todo(self, chat_id, reply_to, raw_link: str) -> bool:
        report = self.store.get_report(chat_id, reply_to)
        if not report:
            return False
        todo = next((e for e in report["entries"] if e.get("status") == TODO and e.get("page_id")), None)
        if todo is None:
            return False
        link = clean_link(raw_link)
        if link is None:
            self.send(chat_id, "That is not a link.")
            return True
        try:
            self.notion().complete_todo(todo["page_id"], link)
        except Exception as e:  # noqa: BLE001
            self.send(chat_id, f"Could not complete the to-do: {config.redact(e)}")
            return True
        self.send(chat_id, f"Completed: {todo['name']} -> {link}")
        return True

    def cmd_status(self, chat_id) -> None:
        st = self.store.status()
        lines = [f"Queued: {st['queued']}. Done: {st['done']}. Failed: {st['failed']}."]
        if st["running_job"]:
            lines.append(f"Working on: {_describe(st['running_job'])}.")
        nxt = st["next_job"]
        if nxt and nxt["not_before"] > time.time():
            waiting = time.strftime("%H:%M", time.localtime(nxt["not_before"]))
            reason = nxt["error"] or "scheduled retry"
            lines.append(f"Waiting until {waiting}: {reason}.")
        elif nxt:
            lines.append(f"Next: {_describe(nxt)}.")
        if self.store.count_queued(PACED_SOURCES):
            reason, until = backlog.pacing(self.budget, now=self.clock())
            if reason:
                when = time.strftime("%H:%M", time.localtime(until))
                lines.append(f"Backlog waiting until {when}: {reason}.")
        self.send(chat_id, "\n".join(lines))

    # sending

    def send(self, chat_id, text: str):
        """Send a plain-text message. Returns its message id, or None if Telegram refused."""
        try:
            sent = self.tg.call("sendMessage", chat_id=chat_id, text=text, disable_web_page_preview=True)
        except TelegramError as e:
            log.warning("send failed: %s", config.redact(e))
            return None
        return sent.get("message_id")

    # working

    def worker_once(self) -> bool:
        """Run one job. Chat jobs always go first and are never paced. Backlog jobs
        only start when the daily cap, the pause and the other-downloader check allow it; while they
        wait, only chat jobs are taken and the caller simply loops."""
        now = self.clock()
        reason, until = "", 0.0
        if self.store.count_queued(PACED_SOURCES):
            reason, until = backlog.pacing(self.budget, now=now)
            if reason.startswith("daily cap"):
                self._announce_cap(reason, until)
        job = self.store.next_job(now=now, sources=("chat",) if reason else None)
        if job is None:
            return False
        paced = job["source"] in PACED_SOURCES
        if paced:
            if backlog.already_done(self.store, job):
                self.store.finish_job(job["id"])
                self.store.record_outcome(job["post_id"], "duplicate", "already processed")
                if job["source"] == "backlog":
                    self._backlog_progress()  # a duplicate can be the last job, so it counts for progress too
                return True
            if not self.budget.take():  # pacing was checked just above; this only guards a race
                self.store.requeue(job["id"], 60, error="daily cap", count_attempt=False)
                return True
        try:
            report = app.run_job(job, self.store, notion=self.notion(), pipeline=self.pipeline())
        except Exception as e:  # noqa: BLE001
            log.error("job %s crashed: %s", job["id"], config.redact(f"{type(e).__name__}: {e}"))
            self.store.fail_job(job["id"], type(e).__name__)
            if job.get("chat_id"):
                self.send(job["chat_id"], "A job failed unexpectedly. The owner can see the log.")
            if paced:
                self._paced_done(job, None, type(e).__name__)
            return True
        if report.hold:
            backlog.hold(self.store, self.clock() + report.hold)
        self.announce(job, report)
        if paced:
            self._paced_done(job, report)
        return True

    def _paced_done(self, job: dict, report, crash: str = "") -> None:
        """Record the result of a backlog job (summary file, progress to the owner)."""
        if report is not None and report.requeued:
            return  # not finished: a later run records the outcome
        if crash:
            outcome, detail = "failed", crash
        elif report.failed:
            outcome, detail = "failed", report.failed
        elif report.saved:
            outcome, detail = "saved", f"{len(report.saved)} item(s)"
        else:
            outcome, detail = "skipped", report.skip_reason or "no resource found"
        self.store.record_outcome(job["post_id"], outcome, detail)
        if job["source"] == "backlog":
            self._backlog_progress()

    def _backlog_progress(self) -> None:
        progress = backlog.run_progress(self.store)
        if progress is None:
            return
        path = backlog.write_run_summary(self.store)
        counts = (f"saved {progress.get('saved', 0)}, skipped {progress.get('skipped', 0)}, "
                  f"failed {progress.get('failed', 0)}")
        if progress["queued"] == 0:
            self.send(self.owner_id, f"Backlog finished: {progress['done']} done ({counts}). Summary: {path}")
        elif progress["done"] % backlog.PROGRESS_EVERY == 0:
            self.send(self.owner_id, f"Backlog: {progress['done']} done ({counts}), {progress['queued']} waiting.")

    def _announce_cap(self, reason: str, until: float) -> None:
        today = time.strftime("%Y-%m-%d", time.localtime(self.clock()))
        if self._cap_notice_day == today:
            return
        self._cap_notice_day = today
        resume = time.strftime("%H:%M", time.localtime(until))
        self.send(self.owner_id, f"Backlog paused: {reason}. It continues at {resume}. New links still go first.")

    def announce(self, job: dict, report) -> None:
        chat_id = job.get("chat_id")
        if chat_id is None:
            return  # backlog jobs report to their own summary file
        if report.requeued:
            return self.send(chat_id, f"Not finished yet: {report.requeued}.")
        if report.failed:
            return self.send(chat_id, f"Could not save this post: {report.failed}.")
        text = format_report(report)
        entries = [{"page_id": s.page_id, "name": s.name, "status": s.status} for s in report.saved]
        for chunk in split_text(text):
            message_id = self.send(chat_id, chunk)
            if message_id and entries:
                self.store.save_report(chat_id, message_id, report.source_url, entries)

    def worker_loop(self) -> None:
        try:
            self.notion().ensure_database()
        except Exception as e:  # noqa: BLE001 - jobs will report their own errors
            log.warning("Notion database check failed: %s", config.redact(e))
        while True:
            try:
                busy = self.worker_once()
            except Exception as e:  # noqa: BLE001
                log.error("worker error: %s", config.redact(f"{type(e).__name__}: {e}"))
                busy = False
            if not busy:
                time.sleep(IDLE_SECONDS)

    # polling

    def run_forever(self) -> None:
        backoff = 5
        while True:
            try:
                self.poll_once()
                backoff = 5
            except Conflict as e:
                log.warning("%s; waiting", e)
                time.sleep(30)
            except TelegramError as e:
                log.warning("poll failed: %s; retry in %ss", e, backoff)
                time.sleep(backoff)
                backoff = min(backoff * 2, 300)


def _describe(job: dict) -> str:
    return f"{job['kind']} {job['post_id']}"


def _running(job: dict | None) -> bool:
    return bool(job) and job["state"] == "running"


def acquire_lock():
    """Single instance: an exclusive lock on a file in the state folder. Keep the returned handle open."""
    import msvcrt  # Windows only, like the rest of this project

    config.STATE_DIR.mkdir(parents=True, exist_ok=True)
    handle = (config.STATE_DIR / "bot.lock").open("a+")
    try:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        handle.close()
        log.error("Scroll Saver bot is already running (lock held); not starting a second copy.")
        raise SystemExit(EXIT_LOCKED) from None
    return handle


def main() -> None:
    config.setup_logging(console=sys.stderr is not None)
    token = config.secret(config.TELEGRAM_TOKEN_VAR)
    if not token:
        log.error("%s is not set; the bot will not start.", config.TELEGRAM_TOKEN_VAR)
        raise SystemExit(EXIT_NO_TOKEN)
    try:
        owner = load_owner()
    except SystemExit as e:
        log.error("%s", e.code)
        raise SystemExit(EXIT_NO_OWNER) from None
    _lock = acquire_lock()  # noqa: F841 - held for the life of the process
    store = Store()
    recovered = store.recover_running()
    if recovered:
        log.info("%d job(s) from an earlier run were queued again", recovered)
    bot = Bot(Telegram(token), store, owner)
    threading.Thread(target=bot.worker_loop, name="worker", daemon=True).start()
    log.info("Scroll Saver bot started")
    bot.run_forever()


if __name__ == "__main__":
    main()
