from types import SimpleNamespace

from scrollsaver import direct
from scrollsaver.models import CHECK, VERIFIED


class Store:
    def __init__(self):
        self.done = set()

    def is_processed(self, key):
        return key in self.done

    def mark_processed(self, key, source):
        self.done.add(key)


def link(url, key, caption=""):
    return SimpleNamespace(url=url, key=key, caption=caption)


def test_documents_never_reach_the_model(monkeypatch):
    sent = []
    monkeypatch.setattr(direct, "_get", lambda url, **kw: {"name": "tool", "description": "A tool", "private": False})
    monkeypatch.setattr("scrollsaver.llm.generate_json",
                        lambda prompt: sent.append(prompt) or ({"labels": [{"n": 0, "domains": ["Web dev"]}]}, "m"))
    monkeypatch.setattr(direct, "_page_title", lambda url: "")
    saved = []
    links = [link("https://github.com/a/tool", "gh:a/tool"),
             link("https://drive.google.com/file/d/SECRETID/view", "url:drive")]
    assert direct.import_links(links, Store(), lambda items, source: saved.append((items[0], source))) == 2
    assert "SECRETID" not in sent[0]
    repo, doc = saved[0][0], saved[1][0]
    assert (repo.type, repo.status, repo.domains) == ("Repo", VERIFIED, ["Web dev"])
    assert (doc.type, doc.status, doc.domains) == ("Website", CHECK, ["Other"])


def test_private_repo_is_not_sent_and_failures_are_retried(monkeypatch):
    monkeypatch.setattr(direct, "_get", lambda url, **kw: {"name": "p", "private": True})
    monkeypatch.setattr("scrollsaver.llm.generate_json", lambda prompt: (_ for _ in ()).throw(AssertionError("sent")))
    store = Store()

    def broken(items, source):
        raise RuntimeError("notion down")

    assert direct.import_links([link("https://github.com/me/p", "gh:me/p")], store, broken) == 0
    assert not store.done
    assert direct.import_links([link("https://github.com/me/p", "gh:me/p")], store, lambda i, s: None) == 1
    assert direct.import_links([link("https://github.com/me/p", "gh:me/p")], store, lambda i, s: None) == 0


class Page:
    def __init__(self, status=200, body="", headers=None):
        self.status_code, self.body = status, body.encode()
        self.headers = headers or {"Content-Type": "text/html; charset=utf-8"}

    def iter_content(self, size):
        yield self.body

    def close(self):
        pass


def pages(monkeypatch, by_url):
    monkeypatch.setattr("scrollsaver.verify._public_host", lambda url: True)
    monkeypatch.setattr(direct.requests, "get", lambda url, **kw: by_url[url])


def test_page_title_is_the_name_and_only_the_title_reaches_the_model(monkeypatch):
    url = "https://docs.google.com/document/d/SECRETID/edit"
    pages(monkeypatch, {url: Page(body="<title>Sample Notes &amp; Links - Google Docs</title>")})
    sent = []
    monkeypatch.setattr("scrollsaver.llm.generate_json",
                        lambda prompt: sent.append(prompt) or ({"labels": [{"n": 0, "domains": ["Career"]}]}, "m"))
    saved = []
    direct.import_links([link(url, "url:doc", "private chat words")], Store(), lambda i, s: saved.append(i[0]))
    assert (saved[0].name, saved[0].domains) == ("Sample Notes & Links", ["Career"])
    assert "SECRETID" not in sent[0] and "private chat words" not in sent[0]


def test_sign_in_redirect_gives_no_title(monkeypatch):
    url = "https://docs.google.com/document/d/x/edit"
    pages(monkeypatch, {url: Page(302, headers={"Location": "https://accounts.google.com/v3/signin"})})
    assert direct._page_title(url) == ""


def test_private_addresses_are_not_fetched(monkeypatch):
    monkeypatch.setattr("scrollsaver.verify._public_host", lambda url: False)
    monkeypatch.setattr(direct.requests, "get", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("fetched")))
    assert direct._page_title("https://192.168.1.1/admin") == ""


def test_names_without_a_title_are_readable():
    notion = "https://x.notion.site/Sample-Reading-List-0123456789abcdef0123456789abcdef"
    assert direct._name_from(notion, "") == "Sample Reading List (x.notion.site)"
    drive = "https://drive.google.com/file/d/1AbC2dEf3GhI4jKl5MnO6pQr7StU8vWx9/view"
    assert direct._name_from(drive, "") == "Shared Google Drive item"
    assert direct._name_from(drive, "Hi, here are the notes: " + drive) == "Hi, here are the notes"


def test_the_generic_notion_title_is_not_a_name(monkeypatch):
    url = "https://x.notion.site/Page"
    pages(monkeypatch, {url: Page(body="<title>Notion | Where teams and agents work together</title>")})
    assert direct._page_title(url) == ""


def test_google_account_numbers_and_ids_are_not_names():
    doc = "https://docs.google.com/document/u/0/d/1AbC2dEf3-GhI4jKl_5MnO6pQr-7sTu8vW/edit"
    assert direct._name_from(doc, "") == "Shared Google document"


def test_the_declared_character_set_is_used(monkeypatch):
    url = "https://example.jp/diary"
    page = Page(headers={"Content-Type": "text/html; charset=shift_jis"})
    page.body = "<title>東京の日記</title>".encode("shift_jis")
    pages(monkeypatch, {url: page})
    assert direct._page_title(url) == "東京の日記"


def test_a_trickling_page_is_cut_off(monkeypatch):
    clock = iter(range(0, 1000, 20))
    monkeypatch.setattr(direct.time, "monotonic", lambda: next(clock))
    page = Page()
    page.iter_content = lambda size: iter([b"<title>Slow</title>"] + [b" "] * 50)
    pages(monkeypatch, {"https://slow.example/": page})
    assert direct._page_title("https://slow.example/") == "Slow"
