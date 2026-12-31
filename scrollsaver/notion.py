"""Notion "Resources" database: create it, save items with the duplicate rule."""
import difflib
import json
import logging
import re
import time
from datetime import date
from urllib.parse import quote, urlsplit

import requests

from . import config, keys
from .models import CHECK, DOMAINS, NEEDS_SCREENSHOT, STATUSES, TODO, TYPES, VERIFIED, Item, Saved

log = logging.getLogger(__name__)

_API = "https://api.notion.com/v1"
_MIN_INTERVAL = 0.35         # about 3 requests a second
_MAX_CHUNK = 1000            # Notion allows 2000 UTF-16 units per rich text item
_SIMILAR = 0.85              # name similarity that makes a row "Check"
_RANK = {VERIFIED: 3, CHECK: 2, TODO: 1, NEEDS_SCREENSHOT: 1}
_last_call = [0.0]
DB_DESCRIPTION = ("Suggestions collected from social media (Instagram reels). Nobody has checked them. "
                  "Review a repo or skill before you install it.")


class NotionError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"Notion {status}: {message}" if status else message)
        self.status = status


# ---------- HTTP ----------

def _call(method: str, path: str, body: dict | None = None) -> dict:
    """One Notion API call. Retries 429 and 5xx; never puts the token in an error."""
    token = config.secret(config.NOTION_TOKEN_VAR)
    if not token:
        raise NotionError(0, f"{config.NOTION_TOKEN_VAR} is not set")
    headers = {"Authorization": f"Bearer {token}", "Notion-Version": config.NOTION_VERSION,
               "Content-Type": "application/json"}
    for attempt in range(5):
        wait = _MIN_INTERVAL - (time.monotonic() - _last_call[0])
        if wait > 0:
            time.sleep(wait)
        _last_call[0] = time.monotonic()
        try:
            resp = requests.request(method, _API + path, headers=headers, json=body, timeout=30)
        except requests.RequestException as exc:
            if attempt == 4:
                raise NotionError(0, f"network error ({type(exc).__name__})") from None
            time.sleep(2 ** attempt)
            continue
        if (resp.status_code == 429 or resp.status_code >= 500) and attempt < 4:
            time.sleep(_retry_delay(resp, attempt))
            continue
        if resp.status_code >= 400:
            raise NotionError(resp.status_code, _error_message(resp))
        if not resp.content:
            return {}
        try:
            return resp.json()
        except ValueError:
            raise NotionError(resp.status_code, "answer was not JSON") from None
    raise NotionError(0, "no answer")


def _retry_delay(resp, attempt: int) -> float:
    try:
        delay = float(resp.headers.get("Retry-After", 2 ** attempt))
    except (TypeError, ValueError):
        delay = 2 ** attempt
    return min(max(delay, 1.0), 60.0)


def _error_message(resp) -> str:
    try:
        message = str(resp.json().get("message", ""))
    except ValueError:
        message = ""
    return (message or f"HTTP {resp.status_code}")[:300]


# ---------- database ----------

def ensure_database() -> str:
    """Return the id of the Resources database, creating it under the parent page if needed."""
    saved = _read_db_id()
    if saved:
        try:
            db = _call("GET", f"/databases/{saved}")
            if not db.get("archived") and not db.get("in_trash"):
                return saved
        except NotionError as exc:
            if exc.status not in (400, 404):
                raise
    db_id = _find_child_database()
    if db_id is None:
        db_id = _call("POST", "/databases", _database_body())["id"]
        log.info("Created the Notion Resources database")
    _write_db_id(db_id)
    return db_id


def _find_child_database() -> str | None:
    if not config.NOTION_PARENT_PAGE_ID:
        raise NotionError(0, "set SCROLLSAVER_NOTION_PAGE_ID to the page that will hold the database")
    cursor = ""
    while True:
        path = f"/blocks/{config.NOTION_PARENT_PAGE_ID}/children?page_size=100"
        if cursor:
            path += f"&start_cursor={quote(cursor)}"
        data = _call("GET", path)
        for block in data.get("results", []):
            child = block.get("child_database") or {}
            if block.get("type") == "child_database" and child.get("title") == config.NOTION_DB_TITLE:
                return block["id"]
        if not data.get("has_more") or not data.get("next_cursor"):
            return None
        cursor = data["next_cursor"]


def _database_body() -> dict:
    return {
        "parent": {"type": "page_id", "page_id": config.NOTION_PARENT_PAGE_ID},
        "title": _rich(config.NOTION_DB_TITLE),
        "description": _rich(DB_DESCRIPTION),
        "properties": {
            "Name": {"title": {}},
            "Type": {"select": {"options": _options(TYPES)}},
            "Domains": {"multi_select": {"options": _options(DOMAINS)}},
            "Summary": {"rich_text": {}},
            "Link": {"url": {}},
            "Install": {"rich_text": {}},
            "Status": {"select": {"options": _options(STATUSES)}},
            "Deadline": {"date": {}},
            "Sources": {"rich_text": {}},
            "Times seen": {"number": {"format": "number"}},
            "Key": {"rich_text": {}},
            "Done": {"checkbox": {}},
        },
    }


def _options(values) -> list[dict]:
    return [{"name": v} for v in values]


def _read_db_id() -> str:
    try:
        data = json.loads(config.NOTION_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    return str(data.get("database_id") or "") if isinstance(data, dict) else ""


def _write_db_id(db_id: str) -> None:
    config.NOTION_FILE.parent.mkdir(parents=True, exist_ok=True)
    config.NOTION_FILE.write_text(json.dumps({"database_id": db_id}), encoding="utf-8")


# ---------- reading rows ----------

def _load_rows(db_id: str) -> list[dict]:
    rows, cursor = [], ""
    while True:
        body = {"page_size": 100}
        if cursor:
            body["start_cursor"] = cursor
        data = _call("POST", f"/databases/{db_id}/query", body)
        rows.extend(_parse(page) for page in data.get("results", []))
        if not data.get("has_more") or not data.get("next_cursor"):
            return rows
        cursor = data["next_cursor"]


def _plain(items) -> str:
    return "".join(i.get("plain_text") or (i.get("text") or {}).get("content", "") for i in items or [])


def _rich_of(props: dict, name: str) -> str:
    return _plain((props.get(name) or {}).get("rich_text"))


def _select_of(props: dict, name: str) -> str:
    return ((props.get(name) or {}).get("select") or {}).get("name", "") or ""


def _parse(page: dict) -> dict:
    props = page.get("properties") or {}
    date = (props.get("Deadline") or {}).get("date") or {}
    return {
        "page_id": page["id"],
        "url": page.get("url", ""),
        "name": _plain((props.get("Name") or {}).get("title")),
        "type": _select_of(props, "Type"),
        "domains": [o.get("name", "") for o in (props.get("Domains") or {}).get("multi_select") or []],
        "summary": _rich_of(props, "Summary"),
        "install": _rich_of(props, "Install"),
        "key": _rich_of(props, "Key"),
        "link": (props.get("Link") or {}).get("url") or "",
        "sources": [s.strip() for s in _rich_of(props, "Sources").splitlines() if s.strip()],
        "times_seen": (props.get("Times seen") or {}).get("number") or 0,
        "status": _select_of(props, "Status"),
        "deadline": date.get("start") or "",
        "done": bool((props.get("Done") or {}).get("checkbox")),
    }


def get(page_id: str) -> dict:
    """The parsed row for a page id."""
    return _parse(_call("GET", f"/pages/{page_id}"))


def exists_source(url: str) -> bool:
    source = _source(url)
    return any(source in row["sources"] for row in _load_rows(ensure_database()))


# ---------- writing ----------

def _rich(text: str) -> list[dict]:
    text = text or ""
    return [{"type": "text", "text": {"content": text[i:i + _MAX_CHUNK]}}
            for i in range(0, len(text), _MAX_CHUNK)]


def _para(text: str) -> dict:
    return {"object": "block", "type": "paragraph", "paragraph": {"rich_text": _rich(text)}}


def _write(row: dict, updates: dict, blocks: list[str] = ()) -> None:
    """Send only the changed fields, then append note paragraphs to the page body."""
    if not updates and not blocks:
        return
    props = {}
    for field, value in updates.items():
        if field == "name":
            props["Name"] = {"title": _rich(value)}
        elif field == "sources":
            props["Sources"] = {"rich_text": _rich("\n".join(value))}
        elif field == "times_seen":
            props["Times seen"] = {"number": value}
        elif field == "domains":
            props["Domains"] = {"multi_select": _options(value)}
        elif field == "summary":
            props["Summary"] = {"rich_text": _rich(value)}
        elif field == "install":
            props["Install"] = {"rich_text": _rich(value)}
        elif field == "key":
            props["Key"] = {"rich_text": _rich(value)}
        elif field == "link":
            props["Link"] = {"url": value or None}
        elif field == "status":
            props["Status"] = {"select": {"name": value}}
        elif field == "deadline":
            props["Deadline"] = {"date": {"start": value} if value else None}
        else:
            raise ValueError(f"unknown field {field}")
    if props:
        _call("PATCH", f"/pages/{row['page_id']}", {"properties": props})
    for text in blocks:
        _call("PATCH", f"/blocks/{row['page_id']}/children", {"children": [_para(text)]})
    row.update(updates)


def _archive(row: dict) -> None:
    _call("PATCH", f"/pages/{row['page_id']}", {"archived": True})


def _create(db_id: str, p: dict, status: str, note: str, source: str) -> dict:
    props = {
        "Name": {"title": _rich(p["name"])},
        "Type": {"select": {"name": p["type"]}},
        "Domains": {"multi_select": _options(p["domains"] or ["Other"])},
        "Summary": {"rich_text": _rich(p["summary"])},
        "Install": {"rich_text": _rich(p["install"])},
        "Key": {"rich_text": _rich(p["key"])},
        "Status": {"select": {"name": status}},
        "Sources": {"rich_text": _rich(source)},
        "Times seen": {"number": 1},
        "Done": {"checkbox": False},
    }
    if p["link"]:
        props["Link"] = {"url": p["link"]}
    if p["deadline"]:
        props["Deadline"] = {"date": {"start": p["deadline"]}}
    body = {"parent": {"database_id": db_id}, "properties": props}
    if note:
        body["children"] = [_para(note)]
    return _call("POST", "/pages", body)


# ---------- duplicate rule ----------

def _source(url: str) -> str:
    """The reel address used as a source: canonical Instagram address, else the cleaned URL."""
    if not url:
        return ""
    post = keys.instagram_post(url)
    return post.url if post else keys.clean_url(url)


def _clean_link(link: str) -> str:
    link = (link or "").strip()
    if not link:
        return ""
    if re.match(r"[a-z][a-z0-9+.-]*:", link, re.I) and not re.match(r"https?://", link, re.I):
        return ""  # mailto:, ftp://, javascript: ... are not web addresses; never rewrite them to https
    url = keys.clean_url(link)
    parts = urlsplit(url)
    if " " in url or "." not in parts.netloc:
        return ""
    return url


def _date(value: str) -> str:
    """A real calendar date as YYYY-MM-DD, else "". Notion rejects 2027-02-30 and the whole save fails."""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value or ""):
        return ""
    try:
        date.fromisoformat(value)
    except ValueError:
        return ""
    return value


def _domains(values) -> list[str]:
    out = []
    for value in values or []:
        if value in DOMAINS and value not in out:
            out.append(value)
    return out


def _note_text(item: Item) -> str:
    parts = [(item.note or "").strip()]
    if item.comment_keyword:
        parts.append(f'Comment "{item.comment_keyword.strip()}" to get it.')
    if item.author:
        parts.append(f"Creator: {item.author.strip()}.")
    return " ".join(part for part in parts if part)


def _prepare(item: Item) -> dict | None:
    """Clean one item. None when it has neither a name nor a usable link."""
    link = _clean_link(item.link)
    name = " ".join((item.name or "").split())[:200] or link
    key = keys.dedupe_key(link, name) if name else ""
    if not key:
        return None
    return {
        "name": name,
        "type": item.type if item.type in TYPES else "Tool",
        "domains": _domains(item.domains),
        "summary": (item.summary or "").strip(),
        "install": (item.install or "").strip(),
        "link": link,
        "key": key,
        "lk": keys.link_key(link),
        "nk": keys.name_key(name),
        "status": item.status if item.status in STATUSES else CHECK,
        "deadline": _date(item.deadline),
        "note": _note_text(item),
    }


def _squash(text: str) -> str:
    return "".join(c for c in (text or "").casefold() if c.isalnum() or c in "+#")


def _similar(a: str, b: str) -> bool:
    ca, cb = _squash(a), _squash(b)
    if not ca or not cb or ca == cb:
        return False
    return difflib.SequenceMatcher(None, ca, cb).ratio() >= _SIMILAR


def _match(rows: list[dict], p: dict) -> dict | None:
    """Exact key first. Otherwise the same name, but only a row without a link when the item has one."""
    if p["lk"]:
        for row in rows:
            if row["key"] == p["lk"]:
                return row
    if not p["nk"]:
        return None
    candidates = [r for r in rows if keys.name_key(r["name"]) == p["nk"]]
    if p["lk"]:
        candidates = [r for r in candidates if not r["link"]]
    return candidates[0] if candidates else None


def _new_row_status(rows: list[dict], p: dict) -> tuple[str, str]:
    """Status and note for a new row. Doubtful names are marked Check, never merged."""
    status, notes = p["status"], []
    if p["lk"] and p["nk"]:
        for row in rows:
            if keys.name_key(row["name"]) == p["nk"] and row["link"] and row["key"] != p["lk"]:
                status = CHECK
                notes.append(f"Same name as '{row['name']}' with a different link.")
                break
    similar = next((r for r in rows if _similar(r["name"], p["name"])), None)
    if similar is not None:
        status = CHECK
        notes.append(f"Name is similar to '{similar['name']}'. Check that it is the same resource.")
    return status, " ".join(notes + [p["note"]]).strip()


def _absorb(row: dict, *, sources, domains, summary, install, deadline, status) -> dict:
    """Field changes for merging other information into a row. Never overwrites filled fields."""
    updates = {}
    known = list(row["sources"])
    new = [s for s in sources if s and s not in known]
    if new:
        updates["sources"] = known + new
        updates["times_seen"] = row["times_seen"] + len(new)
    merged = row["domains"] + [d for d in domains if d not in row["domains"]]
    if merged != row["domains"]:
        updates["domains"] = merged
    if summary and not row["summary"]:
        updates["summary"] = summary
    if install and not row["install"]:
        updates["install"] = install
    if deadline and not row["deadline"]:
        updates["deadline"] = deadline
    if _RANK.get(status, 0) > _RANK.get(row["status"], 0):
        updates["status"] = status
    return updates


def _saved(row: dict, action: str) -> Saved:
    return Saved(page_id=row["page_id"], name=row["name"], action=action, status=row["status"],
                 link=row["link"], url=row["url"])


def save(items: list[Item], source_url: str) -> list[Saved]:
    """Save items from one reel. Repeats merge into their row; items without a name are skipped."""
    db_id = ensure_database()
    source = _source(source_url)
    rows = _load_rows(db_id)
    results = []
    for item in items:
        p = _prepare(item)
        if p is None:
            log.info("Skipped an item without a name or link")
            continue
        row = _match(rows, p)
        if row is not None:
            updates = _absorb(row, sources=[source], domains=p["domains"], summary=p["summary"],
                              install=p["install"], deadline=p["deadline"], status=p["status"])
            blocks = []
            if "sources" in updates and p["note"]:
                blocks.append(p["note"])
            if p["lk"] and not row["link"]:
                updates["link"] = p["link"]
                updates["key"] = p["lk"]
            _write(row, updates, blocks)
            results.append(_saved(row, "merged"))
            continue
        status, note = _new_row_status(rows, p)
        row = _parse(_create(db_id, p, status, note, source))
        rows.append(row)
        results.append(_saved(row, "added"))
    return results


def fix_link(page_id: str, url: str) -> Saved:
    """Set the verified link of a row. If another row already has that link, merge into it."""
    link = _clean_link(url)
    if not link:
        raise ValueError("not a web address")
    key = keys.link_key(link)
    db_id = ensure_database()
    row = get(page_id)
    rows = _load_rows(db_id)
    other = next((r for r in rows if r["key"] == key and r["page_id"] != row["page_id"]), None)
    if other is None:
        updates = {"link": link, "key": key}
        if _RANK[VERIFIED] > _RANK.get(row["status"], 0):
            updates["status"] = VERIFIED
        _write(row, updates)
        return _saved(row, "merged")
    _write(other, _absorb(other, sources=row["sources"], domains=row["domains"], summary=row["summary"],
                          install=row["install"], deadline=row["deadline"], status=VERIFIED))
    _archive(row)
    return _saved(other, "merged")


def complete_todo(page_id: str, url: str) -> Saved:
    """A to-do row gets its link: same as fix_link."""
    return fix_link(page_id, url)


def remove(page_id: str, source_url: str = "") -> str:
    """Remove one reel's source from a row, or archive the row.

    With source_url and other sources left on the row, only that source is removed and the row stays
    ("source_removed", or "unchanged" when the reel was not on the row). Otherwise the row is archived
    ("archived"), which is also what an empty source_url does.
    """
    row = get(page_id)
    source = _source(source_url)
    if source and source not in row["sources"]:
        return "unchanged"
    others = [s for s in row["sources"] if s != source]
    if source and others:
        _write(row, {"sources": others, "times_seen": max(1, row["times_seen"] - 1)})
        return "source_removed"
    _archive(row)
    return "archived"
