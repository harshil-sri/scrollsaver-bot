import copy
import json

import pytest

from scrollsaver import config, keys, notion
from scrollsaver.models import CHECK, TODO, VERIFIED, Item, Saved

REEL_A = "https://www.instagram.com/reel/AAA111/?igsh=x"
REEL_B = "https://www.instagram.com/reel/BBB222/?igsh=y"
REEL_C = "https://www.instagram.com/reel/CCC333/"
SRC_A = "https://www.instagram.com/reel/AAA111/"   # canonical form from keys.instagram_post
SRC_B = "https://www.instagram.com/reel/BBB222/"


class FakeNotion:
    """In-memory stand-in for the Notion endpoints notion.py uses. Stores pages the way Notion does."""

    def __init__(self, page_size=100):
        self.page_size = page_size
        self.databases = {}
        self.pages = {}
        self.parent_children = []
        self.calls = []
        self._n = 0

    def _id(self):
        self._n += 1
        return f"00000000-0000-0000-0000-{self._n:012d}"

    def add_database(self, title):
        db_id = self._id()
        self.databases[db_id] = {"id": db_id, "object": "database", "archived": False,
                                 "title": notion._rich(title), "properties": {}}
        # In Notion the child_database block has the database id.
        self.parent_children.append({"id": db_id, "type": "child_database",
                                     "child_database": {"title": title}})
        return db_id

    def call(self, method, path, body=None):
        self.calls.append((method, path))
        body = copy.deepcopy(body) if body is not None else None
        base, _, query = path.partition("?")
        args = dict(p.split("=", 1) for p in query.split("&") if "=" in p)
        parts = base.strip("/").split("/")
        if method == "GET" and parts[0] == "databases":
            db = self.databases.get(parts[1])
            if db is None:
                raise notion.NotionError(404, "Could not find database")
            return copy.deepcopy(db)
        if method == "GET" and parts[0] == "blocks" and parts[2] == "children":
            start = int(args.get("start_cursor", 0))
            chunk = self.parent_children[start:start + self.page_size]
            more = start + len(chunk) < len(self.parent_children)
            return {"results": copy.deepcopy(chunk), "has_more": more,
                    "next_cursor": str(start + len(chunk)) if more else None}
        if method == "POST" and parts == ["databases"]:
            db_id = self._id()
            db = {"id": db_id, "object": "database", "archived": False, "title": body["title"],
                  "properties": body["properties"]}
            self.databases[db_id] = db
            self.parent_children.append({"id": db_id, "type": "child_database",
                                         "child_database": {"title": body["title"][0]["text"]["content"]}})
            return copy.deepcopy(db)
        if method == "POST" and len(parts) == 3 and parts[0] == "databases" and parts[2] == "query":
            rows = [p for p in self.pages.values()
                    if not p["archived"] and p["parent"].get("database_id") == parts[1]]
            start = int(body.get("start_cursor") or 0)
            chunk = rows[start:start + self.page_size]
            more = start + len(chunk) < len(rows)
            return {"object": "list", "results": copy.deepcopy(chunk), "has_more": more,
                    "next_cursor": str(start + len(chunk)) if more else None}
        if method == "POST" and parts == ["pages"]:
            page_id = self._id()
            page = {"id": page_id, "object": "page", "archived": False,
                    "url": f"https://www.notion.so/{page_id.replace('-', '')}",
                    "parent": body["parent"], "properties": _norm(body["properties"]),
                    "children": _norm_children(body.get("children", []))}
            self.pages[page_id] = page
            return copy.deepcopy(page)
        if method == "PATCH" and parts[0] == "pages":
            page = self.pages[parts[1]]
            if "archived" in body:
                page["archived"] = body["archived"]
            page["properties"].update(_norm(body.get("properties", {})))
            return copy.deepcopy(page)
        if method == "PATCH" and parts[0] == "blocks":
            self.pages[parts[1]]["children"].extend(_norm_children(body["children"]))
            return {"results": []}
        if method == "GET" and parts[0] == "pages":
            return copy.deepcopy(self.pages[parts[1]])
        raise AssertionError(f"unexpected call {method} {path}")

    # helpers for tests
    def live_pages(self):
        return [p for p in self.pages.values() if not p["archived"]]

    def page_named(self, name):
        for page in self.live_pages():
            if _plain(page["properties"]["Name"]["title"]) == name:
                return page
        raise AssertionError(f"no live row named {name}")

    def writes(self):
        return [(m, p) for m, p in self.calls if m in ("POST", "PATCH") and not p.endswith("/query")]

    def set_rich(self, page_id, field, text):
        self.pages[page_id]["properties"][field] = _norm({field: {"rich_text": notion._rich(text)}})[field]


def _plain(items):
    return "".join(i["plain_text"] for i in items)


def _norm_children(blocks):
    out = []
    for block in blocks:
        block = copy.deepcopy(block)
        if block.get("type") == "paragraph":
            block["paragraph"] = _norm({"x": {"rich_text": block["paragraph"]["rich_text"]}})["x"]
        out.append(block)
    return out


def _norm(props):
    out = {}
    for name, value in props.items():
        value = dict(value)
        for kind in ("title", "rich_text"):
            if kind in value:
                value[kind] = [{"type": "text", "plain_text": t["text"]["content"], "text": t["text"]}
                               for t in value[kind]]
        out[name] = value
    return out


@pytest.fixture
def fake(monkeypatch, tmp_path):
    f = FakeNotion(page_size=2)
    monkeypatch.setattr(notion, "_call", f.call)
    monkeypatch.setattr(config, "NOTION_FILE", tmp_path / "notion.json")
    return f


def item(name, link="", **kw):
    return Item(name=name, link=link, **kw)


def test_same_reel_twice_adds_nothing(fake):
    items = [item("Skill Creator", "https://github.com/anthropics/skills", type="Skill", domains=["Agents and Claude skills"])]
    first = notion.save(items, REEL_A)
    fake.calls.clear()
    second = notion.save(items, REEL_A)
    assert [s.action for s in first] == ["added"]
    assert [s.action for s in second] == ["merged"]
    assert second[0].page_id == first[0].page_id
    assert fake.writes() == []  # no PATCH, no POST: nothing changed
    row = notion.get(first[0].page_id)
    assert row["times_seen"] == 1 and row["sources"] == [SRC_A]
    assert len(fake.live_pages()) == 1


def test_same_repo_different_tracking_parameters_is_one_row(fake):
    notion.save([item("Skills", "https://github.com/anthropics/skills?igsh=1")], REEL_A)
    notion.save([item("Anthropic skills", "https://www.github.com/Anthropics/Skills/?utm_source=ig")], REEL_B)
    assert len(fake.live_pages()) == 1
    row = notion.get(fake.live_pages()[0]["id"])
    assert row["times_seen"] == 2
    assert row["sources"] == [SRC_A, SRC_B]
    assert row["key"] == "gh:anthropics/skills"


def test_name_only_row_gets_link_later(fake):
    notion.save([item("Ruff")], REEL_A)
    row_before = notion.get(fake.live_pages()[0]["id"])
    assert row_before["link"] == "" and row_before["key"] == "name:ruff"
    results = notion.save([item("Ruff", "https://github.com/astral-sh/ruff", status=VERIFIED)], REEL_B)
    assert len(fake.live_pages()) == 1
    assert results[0].action == "merged"
    row = notion.get(results[0].page_id)
    assert row["link"] == "https://github.com/astral-sh/ruff"
    assert row["key"] == "gh:astral-sh/ruff"
    assert row["status"] == VERIFIED
    assert row["sources"] == [SRC_A, SRC_B]


def test_same_name_with_two_links_is_not_merged(fake):
    notion.save([item("Notes app", "https://github.com/one/notes", status=VERIFIED)], REEL_A)
    results = notion.save([item("Notes app", "https://github.com/two/notes", status=VERIFIED)], REEL_B)
    assert len(fake.live_pages()) == 2
    assert results[0].action == "added"
    assert results[0].status == CHECK
    page = fake.pages[results[0].page_id]
    note = _plain(page["children"][0]["paragraph"]["rich_text"])
    assert "Same name" in note


def test_similar_names_are_marked_check(fake):
    notion.save([item("Claude Skill Creator", status=VERIFIED)], REEL_A)
    results = notion.save([item("Claude Skills Creator", status=VERIFIED)], REEL_B)
    assert len(fake.live_pages()) == 2
    assert results[0].status == CHECK
    note = _plain(fake.pages[results[0].page_id]["children"][0]["paragraph"]["rich_text"])
    assert "similar" in note


def test_user_edits_are_kept_and_done_is_untouched(fake):
    first = notion.save([item("Tool X", "https://example.com/x", summary="auto summary", install="pip x")], REEL_A)
    page_id = first[0].page_id
    fake.set_rich(page_id, "Summary", "my own words")
    fake.pages[page_id]["properties"]["Done"] = {"checkbox": True}
    notion.save([item("Tool X", "https://example.com/x", summary="other auto", install="npm x",
                      domains=["Web dev"])], REEL_B)
    row = notion.get(page_id)
    assert row["summary"] == "my own words"
    assert row["install"] == "pip x"
    assert row["done"] is True
    assert "Web dev" in row["domains"]


def test_status_only_moves_up(fake):
    notion.save([item("Thing", "https://example.com/t", status=VERIFIED)], REEL_A)
    results = notion.save([item("Thing", "https://example.com/t", status=TODO)], REEL_B)
    assert results[0].status == VERIFIED


def test_pagination_finds_rows_on_later_pages(fake):
    names = ["Alpha", "Bravo", "Charlie", "Delta", "Echo"]
    notion.save([item(n, f"https://github.com/owner/{n.lower()}") for n in names], REEL_A)
    assert len(fake.live_pages()) == 5
    results = notion.save([item("Echo", "https://github.com/owner/echo")], REEL_B)
    assert results[0].action == "merged"
    assert len(fake.live_pages()) == 5


def test_remove_one_of_several_sources_keeps_the_row(fake):
    first = notion.save([item("Repo R", "https://github.com/o/r")], REEL_A)
    notion.save([item("Repo R", "https://github.com/o/r")], REEL_B)
    page_id = first[0].page_id
    assert notion.remove(page_id, REEL_A) == "source_removed"
    row = notion.get(page_id)
    assert row["sources"] == [SRC_B]
    assert row["times_seen"] == 1
    assert len(fake.live_pages()) == 1
    assert notion.remove(page_id, REEL_B) == "archived"
    assert fake.live_pages() == []


def test_remove_with_unknown_source_changes_nothing(fake):
    first = notion.save([item("Repo Q", "https://github.com/o/q")], REEL_A)
    notion.save([item("Repo Q", "https://github.com/o/q")], REEL_B)
    assert notion.remove(first[0].page_id, REEL_C) == "unchanged"
    assert notion.get(first[0].page_id)["sources"] == [SRC_A, SRC_B]


def test_fix_link_without_collision_sets_link(fake):
    first = notion.save([item("Mystery tool")], REEL_A)
    result = notion.fix_link(first[0].page_id, "https://example.com/tool?utm_source=x")
    assert result.page_id == first[0].page_id
    row = notion.get(first[0].page_id)
    assert row["link"] == "https://example.com/tool"
    assert row["key"] == "url:example.com/tool"
    assert row["status"] == VERIFIED


def test_fix_link_colliding_with_another_row_merges_and_archives(fake):
    keep = notion.save([item("Tool A", "https://github.com/o/tool")], REEL_A)
    other = notion.save([item("Tool B")], REEL_B)
    result = notion.fix_link(other[0].page_id, "https://github.com/o/tool/")
    assert result.page_id == keep[0].page_id
    assert len(fake.live_pages()) == 1
    row = notion.get(keep[0].page_id)
    assert row["sources"] == [SRC_A, SRC_B]
    assert row["times_seen"] == 2


def test_complete_todo_sets_link(fake):
    first = notion.save([item("Secret course", comment_keyword="GUIDE", status=TODO)], REEL_A)
    result = notion.complete_todo(first[0].page_id, "https://example.com/course")
    assert result.status == VERIFIED
    assert notion.get(first[0].page_id)["link"] == "https://example.com/course"


def test_fix_link_rejects_non_web_address(fake):
    first = notion.save([item("Thing")], REEL_A)
    with pytest.raises(ValueError):
        notion.fix_link(first[0].page_id, "not a link")


def test_exists_source(fake):
    notion.save([item("Thing", "https://example.com/t")], REEL_A)
    assert notion.exists_source(REEL_A + "?igsh=abc")
    assert not notion.exists_source(REEL_C)


def test_invalid_link_is_dropped_but_row_saved(fake):
    results = notion.save([item("Plain idea", "not a real url at all")], REEL_A)
    assert results[0].link == ""
    assert "Link" not in fake.pages[results[0].page_id]["properties"]


def test_items_without_name_or_link_are_skipped(fake):
    results = notion.save([item("   "), item("Real one")], REEL_A)
    assert [r.name for r in results] == ["Real one"]


def test_long_text_is_split_into_rich_text_chunks(fake):
    long_summary = "x" * 2500
    results = notion.save([item("Long", summary=long_summary)], REEL_A)
    stored = fake.pages[results[0].page_id]["properties"]["Summary"]["rich_text"]
    assert "".join(t["plain_text"] for t in stored) == long_summary
    assert all(len(t["text"]["content"]) <= 1000 for t in stored)


def test_sources_are_one_per_line_and_deadline_is_a_date(fake):
    notion.save([item("Programme", "https://example.org/p", type="Program", deadline="2027-03-01")], REEL_A)
    notion.save([item("Programme", "https://example.org/p", deadline="someday")], REEL_B)
    row = notion.get(fake.live_pages()[0]["id"])
    assert row["deadline"] == "2027-03-01"
    assert row["sources"] == [SRC_A, SRC_B]


def test_note_is_written_to_the_body_once_per_new_source(fake):
    notion.save([item("Tool Z", "https://example.com/z", note="Seen on screen only")], REEL_A)
    page = fake.live_pages()[0]
    assert _plain(page["children"][0]["paragraph"]["rich_text"]) == "Seen on screen only"
    notion.save([item("Tool Z", "https://example.com/z", note="Seen on screen only")], REEL_A)
    assert len(page["children"]) == 1


def test_ensure_database_creates_once_and_reuses_saved_id(fake):
    db_id = notion.ensure_database()
    assert notion.ensure_database() == db_id
    assert sum(1 for m, p in fake.calls if m == "POST" and p == "/databases") == 1
    assert json.loads(config.NOTION_FILE.read_text(encoding="utf-8"))["database_id"] == db_id


def test_ensure_database_finds_existing_child_database(fake):
    existing = fake.add_database(config.NOTION_DB_TITLE)
    assert notion.ensure_database() == existing
    assert not any(m == "POST" for m, _ in fake.calls)


def test_ensure_database_finds_it_past_the_first_page_of_children(fake):
    for i in range(3):
        fake.add_database(f"Other {i}")
    existing = fake.add_database(config.NOTION_DB_TITLE)
    assert notion.ensure_database() == existing


def test_ensure_database_replaces_a_deleted_saved_id(fake):
    config.NOTION_FILE.write_text(json.dumps({"database_id": "gone"}), encoding="utf-8")
    db_id = notion.ensure_database()
    assert db_id != "gone"
    assert json.loads(config.NOTION_FILE.read_text(encoding="utf-8"))["database_id"] == db_id


class _Resp:
    def __init__(self, status, payload=None, headers=None):
        self.status_code = status
        self._payload = payload or {}
        self.headers = headers or {}
        self.content = json.dumps(self._payload).encode()

    def json(self):
        return self._payload


def test_call_retries_429_and_never_leaks_the_token(monkeypatch):
    token = "secret_token_value_123"
    monkeypatch.setenv(config.NOTION_TOKEN_VAR, token)
    responses = iter([_Resp(429, {}, {"Retry-After": "2"}), _Resp(200, {"ok": True})])
    sleeps = []
    seen_headers = []

    def fake_request(method, url, headers, json, timeout):
        assert timeout
        seen_headers.append(headers)
        return next(responses)

    monkeypatch.setattr(notion.requests, "request", fake_request)
    monkeypatch.setattr(notion.time, "sleep", sleeps.append)
    assert notion._call("GET", "/pages/x") == {"ok": True}
    assert 2.0 in sleeps
    assert seen_headers[0]["Notion-Version"] == config.NOTION_VERSION

    monkeypatch.setattr(notion.requests, "request", lambda *a, **k: _Resp(401, {"message": "API token is invalid."}))
    with pytest.raises(notion.NotionError) as err:
        notion._call("GET", "/pages/x")
    assert err.value.status == 401
    assert token not in str(err.value)


def test_non_json_200_body_is_a_notion_error_not_a_value_error(monkeypatch):
    token = "secret_token_value_123"
    monkeypatch.setenv(config.NOTION_TOKEN_VAR, token)

    class HtmlResp(_Resp):
        content = b"<html>maintenance</html>"

        def json(self):
            raise ValueError("Expecting value")

    monkeypatch.setattr(notion.requests, "request", lambda *a, **k: HtmlResp(200))
    monkeypatch.setattr(notion.time, "sleep", lambda s: None)
    with pytest.raises(notion.NotionError) as err:
        notion._call("GET", "/pages/x")
    assert err.value.status == 200
    assert token not in str(err.value)


def test_call_without_token_fails_before_any_request(monkeypatch):
    monkeypatch.delenv(config.NOTION_TOKEN_VAR, raising=False)
    monkeypatch.setattr(notion.requests, "request", lambda *a, **k: pytest.fail("no request expected"))
    with pytest.raises(notion.NotionError):
        notion._call("GET", "/pages/x")


def test_impossible_dates_are_dropped_so_notion_accepts_the_save(fake):
    results = notion.save([item("Programme X", "https://example.org/x", deadline="2027-02-30")], REEL_A)
    assert notion.get(results[0].page_id)["deadline"] == ""
    assert "Deadline" not in fake.pages[results[0].page_id]["properties"]


def test_non_web_links_are_never_rewritten_to_https(fake):
    assert notion._clean_link("mailto:me@example.com") == ""
    assert notion._clean_link("ftp://files.example.com/a") == ""
    assert notion._clean_link("javascript:alert(1).x") == ""
    results = notion.save([item("Mail thing", "mailto:me@example.com")], REEL_A)
    assert results[0].link == ""
    with pytest.raises(ValueError):
        notion.fix_link(results[0].page_id, "ftp://files.example.com/a")


def test_remove_of_a_reel_not_on_the_row_archives_nothing(fake):
    first = notion.save([item("Lonely", "https://github.com/o/lonely")], REEL_A)
    fake.pages[first[0].page_id]["properties"]["Sources"] = {"rich_text": []}
    assert notion.remove(first[0].page_id, REEL_C) == "unchanged"
    assert len(fake.live_pages()) == 1


def test_exact_public_names_exist():
    for name in ("ensure_database", "save", "get", "remove", "fix_link", "complete_todo", "exists_source"):
        assert callable(getattr(notion, name))


def test_write_can_rename_a_row(fake):
    first = notion.save([item("https://example.com/x", link="https://example.com/x")], REEL_A)
    notion._write(notion.get(first[0].page_id), {"name": "A better name"})
    assert notion.get(first[0].page_id)["name"] == "A better name"
