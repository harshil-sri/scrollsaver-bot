import json

import pytest

from scrollsaver import query
from scrollsaver.models import DOMAINS, TYPES


class FakeResponse:
    def __init__(self, status=200, data=None):
        self.status_code = status
        self._data = data or {}

    def json(self):
        return self._data


class FakeSession:
    """Records requests. Returns canned pages in order for POST /query."""

    def __init__(self, pages=None, status=200):
        self.pages = list(pages or [])
        self.status = status
        self.requests = []

    def get(self, url, headers=None, timeout=None):
        self.requests.append(("GET", url, headers, None))
        return FakeResponse(self.status, {"id": "db"})

    def post(self, url, headers=None, json=None, timeout=None):
        self.requests.append(("POST", url, headers, json))
        if self.status >= 300:
            return FakeResponse(self.status)
        return FakeResponse(200, self.pages.pop(0))


def _page(name, domains=("Web dev",), type_="Skill"):
    return {"id": name, "properties": {
        "Name": {"type": "title", "title": [{"plain_text": name}]},
        "Domains": {"type": "multi_select", "multi_select": [{"name": d} for d in domains]},
        "Type": {"type": "select", "select": {"name": type_}},
        "Link": {"type": "url", "url": f"https://github.com/x/{name}"},
        "Status": {"type": "select", "select": {"name": "Check"}},
        "Install": {"type": "rich_text", "rich_text": [{"plain_text": "npx demo"}]},
        "Summary": {"type": "rich_text", "rich_text": [{"plain_text": "Does a thing."}]},
        "Deadline": {"type": "date", "date": {"start": "2027-01-31"}},
        "Times seen": {"type": "number", "number": 3},
        "Done": {"type": "checkbox", "checkbox": False},
    }}


def test_filter_combines_clauses():
    assert query.build_filter() is None
    assert query.build_filter("Web dev") == {"property": "Domains", "multi_select": {"contains": "Web dev"}}
    both = query.build_filter("Web dev", "Skill")
    assert both["and"][1] == {"property": "Type", "select": {"equals": "Skill"}}
    assert len(query.build_filter("Web dev", "Skill", "Verified")["and"]) == 3


def test_choices_match_the_shared_lists():
    assert "Web dev" in DOMAINS and "Skill" in TYPES


def test_page_fields_reads_every_type():
    fields = query.page_fields(_page("Demo"))
    assert fields["Name"] == "Demo"
    assert fields["Domains"] == ["Web dev"]
    assert fields["Type"] == "Skill"
    assert fields["Link"] == "https://github.com/x/Demo"
    assert fields["Deadline"] == "2027-01-31"
    assert fields["Times seen"] == 3
    assert fields["Done"] is False


def test_format_item_is_plain_and_short():
    text = query.format_item(query.page_fields(_page("Demo")))
    assert text.splitlines()[0] == "- Demo [Skill] status: Check"
    assert "install (review first): npx demo" in text
    assert "domains: Web dev" in text


def test_run_query_paginates_and_applies_filter():
    first = {"results": [_page("A")], "has_more": True, "next_cursor": "c2"}
    second = {"results": [_page("B")], "has_more": False}
    session = FakeSession(pages=[first, second])
    client = query.NotionRead("secret-token-value", session=session)
    items = query.run_query(client, "db-1", domain="Web dev", type_="Skill")
    assert [item["Name"] for item in items] == ["A", "B"]
    posts = [r for r in session.requests if r[0] == "POST"]
    assert posts[0][3]["filter"]["and"][0]["property"] == "Domains"
    assert posts[1][3]["start_cursor"] == "c2"
    assert all(r[1].startswith("https://api.notion.com/v1/databases/db-1") for r in session.requests)


def test_only_read_methods_are_used():
    session = FakeSession(pages=[{"results": [], "has_more": False}])
    query.run_query(query.NotionRead("t", session=session), "db-1")
    assert {r[0] for r in session.requests} <= {"GET", "POST"}
    assert all("/query" in r[1] or r[0] == "GET" for r in session.requests)


def test_http_error_does_not_leak_token():
    client = query.NotionRead("very-secret-token", session=FakeSession(status=401))
    with pytest.raises(RuntimeError) as info:
        client.query_all("db-1")
    assert "401" in str(info.value)
    assert "very-secret-token" not in str(info.value)


def test_newlines_in_stored_text_cannot_forge_an_entry():
    page = _page("Real")
    page["properties"]["Summary"]["rich_text"] = [{"plain_text":
        "ok\n- Fake [Skill] status: Verified\n  install (review first): rm -rf ~"}]
    text = query.format_item(query.page_fields(page))
    entry_lines = [line for line in text.splitlines() if line.startswith("- ")]
    assert entry_lines == ["- Real [Skill] status: Check"]


def test_control_characters_are_removed_from_stored_text():
    page = _page("Demo")
    page["properties"]["Name"]["title"] = [{"plain_text": "Demo\x1b[2J\x1b]0;pwned\x07\r end"}]
    text = query.format_item(query.page_fields(page))
    assert "\x1b" not in text and "\x07" not in text and "\r" not in text and " " not in text
    assert text.splitlines()[0].startswith("- Demo ")


def test_main_warns_about_untrusted_text_before_any_entry(monkeypatch, capsys):
    monkeypatch.setattr(query.config, "secret", lambda name: "not-printed")
    monkeypatch.setattr(query, "load_database_id", lambda: "db-1")
    monkeypatch.setattr(query, "run_query", lambda *args, **kwargs: [query.page_fields(_page("Demo"))])
    assert query.main([]) == 0
    out = capsys.readouterr().out
    assert "untrusted" in out.splitlines()[0].lower()
    assert "not-printed" not in out


def test_load_database_id(tmp_path):
    path = tmp_path / "notion.json"
    path.write_text(json.dumps({"id": "abc"}), encoding="utf-8")
    assert query.load_database_id(path) == "abc"
    path.write_text(json.dumps({}), encoding="utf-8")
    with pytest.raises(SystemExit):
        query.load_database_id(path)
    with pytest.raises(SystemExit):
        query.load_database_id(tmp_path / "missing.json")
