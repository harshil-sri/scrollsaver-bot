"""Tests for scrollsaver.verify. No network: every search and HTTP call is replaced."""
import json
from types import SimpleNamespace

import pytest
import requests

from scrollsaver import verify
from scrollsaver.models import CHECK, TODO, VERIFIED, Evidence, Item

REAL_EXISTS = verify._exists


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Any real HTTP, yt-dlp call or sleep fails the test. Tests that need a call replace it."""
    def blocked(*a, **k):
        raise AssertionError("network or subprocess call in a unit test")
    monkeypatch.setattr(verify.requests, "get", blocked)
    monkeypatch.setattr(verify.requests, "post", blocked)
    monkeypatch.setattr(verify.subprocess, "run", blocked)
    monkeypatch.setattr(verify, "_readme", lambda owner, repo: "")   # empty README unless a test sets one
    monkeypatch.setattr(verify.time, "sleep", lambda s: None)
    monkeypatch.setattr(verify, "_exists", lambda cand: True)      # addresses answer unless a test says not
    monkeypatch.setattr(verify, "_channel_title", lambda url: "")
    verify._last_github[0] = 0.0


def repo(owner, name, *, fork=False, stars=100):
    return {"html_url": f"https://github.com/{owner}/{name}", "name": name,
            "full_name": f"{owner}/{name}", "owner": {"login": owner}, "fork": fork,
            "stargazers_count": stars}


def no_search(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("no search expected")
    monkeypatch.setattr(verify, "_search", boom)


def run(monkeypatch, item, cands, text=""):
    monkeypatch.setattr(verify, "_search", lambda kind, name, author: cands)
    return verify.verify(item, Evidence(caption=text))


# ---- name and author matching --------------------------------------------------------

def test_norm_ignores_case_spaces_and_punctuation():
    assert verify._norm("Next.js") == verify._norm("nextjs")
    assert verify._norm("C++") == "c++"
    assert verify._norm("  ") == ""


def test_repo_with_matching_name_and_author_is_verified(monkeypatch):
    cand = verify._repo_cand(repo("heygen-com", "hyperframes"))
    out = run(monkeypatch, Item(name="HyperFrames", type="Repo", author="heygen-com"), [cand])
    assert out.status == VERIFIED
    assert out.link == "https://github.com/heygen-com/hyperframes"


def test_owner_repo_name_matches_full_name(monkeypatch):
    cand = verify._repo_cand(repo("emilkowalski", "skills"))
    out = run(monkeypatch, Item(name="emilkowalski skills", type="Skill", author="emilkowalski"), [cand])
    assert out.status == VERIFIED
    assert out.link == "https://github.com/emilkowalski/skills"


def test_made_up_name_gets_no_link(monkeypatch):
    cand = verify._repo_cand(repo("someone", "totally-unrelated-thing"))
    out = run(monkeypatch, Item(name="Zorblax Quantum Lattice", type="Tool"), [cand])
    assert out.status == CHECK
    assert out.link == ""


def test_generic_name_without_author_is_not_verified(monkeypatch):
    cand = verify._repo_cand(repo("randomperson", "skills"))
    out = run(monkeypatch, Item(name="skills", type="Skill"), [cand])
    assert out.status == CHECK
    assert out.link == "https://github.com/randomperson/skills"


def test_wrong_author_is_only_a_weak_match(monkeypatch):
    cand = verify._repo_cand(repo("lookalike", "impeccable"))
    out = run(monkeypatch, Item(name="Impeccable", type="Skill", author="pbakaus"), [cand])
    assert out.status == CHECK
    assert out.link == "https://github.com/lookalike/impeccable"


def test_fork_with_the_same_name_is_a_lookalike(monkeypatch):
    fork = verify._repo_cand(repo("someone", "remotion", fork=True))
    out = run(monkeypatch, Item(name="Remotion", type="Repo"), [fork])
    assert out.status == CHECK


def test_several_equally_good_matches_stay_check(monkeypatch):
    a = verify._repo_cand(repo("alice", "remotion"))
    b = verify._repo_cand(repo("bob", "remotion"))
    out = run(monkeypatch, Item(name="Remotion", type="Repo"), [a, b])
    assert out.status == CHECK
    assert out.link in ("https://github.com/alice/remotion", "https://github.com/bob/remotion")


def test_famous_repo_beats_a_tiny_same_name_repo_without_author(monkeypatch):
    famous = verify._repo_cand(repo("remotion-dev", "remotion", stars=20000))
    tiny = verify._repo_cand(repo("nobody", "remotion", stars=3))
    out = run(monkeypatch, Item(name="Remotion", type="Repo"), [tiny, famous])
    assert out.status == VERIFIED
    assert out.link == "https://github.com/remotion-dev/remotion"


def test_two_comparable_same_name_repos_without_author_stay_check(monkeypatch):
    a = verify._repo_cand(repo("alice", "remotion", stars=900))
    b = verify._repo_cand(repo("bob", "remotion", stars=700))
    out = run(monkeypatch, Item(name="Remotion", type="Repo"), [a, b])
    assert out.status == CHECK


def test_matching_author_breaks_the_tie(monkeypatch):
    a = verify._repo_cand(repo("alice", "remotion"))
    b = verify._repo_cand(repo("remotion-dev", "remotion"))
    out = run(monkeypatch, Item(name="Remotion", type="Repo", author="remotion-dev"), [a, b])
    assert out.status == VERIFIED
    assert out.link == "https://github.com/remotion-dev/remotion"


def test_repo_and_its_own_website_are_not_rivals(monkeypatch):
    repo_hit = verify._repo_cand(repo("firecrawl", "firecrawl", stars=50000))
    site = verify._from_url("https://www.firecrawl.dev", "Firecrawl")
    out = run(monkeypatch, Item(name="Firecrawl", type="Tool", author="firecrawl"), [site, repo_hit])
    assert out.status == VERIFIED
    assert out.link == "https://github.com/firecrawl/firecrawl"


def test_video_needs_its_channel(monkeypatch):
    cand = verify._Cand(url="https://www.youtube.com/watch?v=abcdefgh", kind="video",
                        owner_text="Some Channel", title="Remotion tutorial for beginners")
    out = run(monkeypatch, Item(name="Remotion", type="Video"), [cand])
    assert out.status == CHECK
    assert out.link == "https://www.youtube.com/watch?v=abcdefgh"

    own = verify._Cand(url="https://www.youtube.com/watch?v=abcdefgh", kind="video",
                       owner_text="Remotion", title="Remotion tutorial for beginners")
    out = run(monkeypatch, Item(name="Remotion", type="Video", author="Remotion"), [own])
    assert out.status == VERIFIED


def test_web_result_matches_by_domain_label(monkeypatch):
    cand = verify._from_url("https://docs.firecrawl.dev/introduction", "Firecrawl docs")
    out = run(monkeypatch, Item(name="Firecrawl", type="Tool", author="firecrawl"), [cand])
    assert out.status == VERIFIED
    assert out.link == "https://docs.firecrawl.dev/introduction"


def test_page_title_alone_is_only_weak_without_author(monkeypatch):
    plugin = verify._from_url("https://chatgpt.com/plugins/remotion-plugin", "Remotion")
    out = run(monkeypatch, Item(name="Remotion", type="Website"), [plugin])
    assert out.status == CHECK
    assert out.link == "https://chatgpt.com/plugins/remotion-plugin"


def test_github_host_label_is_not_treated_as_a_name(monkeypatch):
    cand = verify._from_url("https://github.com/someone/other", "GitHub")
    out = run(monkeypatch, Item(name="GitHub", type="Website"), [cand])
    assert out.status == CHECK


# ---- link sources and statuses -------------------------------------------------------

def test_literal_link_in_the_reel_is_used_without_search(monkeypatch):
    no_search(monkeypatch)
    text = "Get it here: https://github.com/heygen-com/hyperframes"
    out = verify.verify(Item(name="HyperFrames", type="Repo", author="heygen-com"), Evidence(caption=text))
    assert out.status == VERIFIED
    assert out.link == "https://github.com/heygen-com/hyperframes"


def test_todo_item_gets_no_search_and_no_link(monkeypatch):
    no_search(monkeypatch)
    out = verify.verify(Item(name="Secret course", type="Course", status=TODO), Evidence())
    assert out.status == TODO
    assert out.link == ""


def test_tip_needs_no_search(monkeypatch):
    no_search(monkeypatch)
    out = verify.verify(Item(name="Use a shorter prompt", type="Tip"), Evidence())
    assert out.link == ""


def test_no_name_is_check(monkeypatch):
    no_search(monkeypatch)
    out = verify.verify(Item(name="  "), Evidence())
    assert out.status == CHECK


def test_verified_repo_gets_its_install_line(monkeypatch):
    cand = verify._repo_cand(repo("emilkowalski", "skills"))
    monkeypatch.setattr(verify, "_readme", lambda o, r: "```bash\nnpx skills add emilkowalski/skills\n```")
    out = run(monkeypatch, Item(name="emilkowalski skills", type="Skill", author="emilkowalski"), [cand])
    assert out.status == VERIFIED
    assert out.install == "npx skills add emilkowalski/skills"


def test_check_repo_gets_no_install_line(monkeypatch):
    cand = verify._repo_cand(repo("lookalike", "impeccable"))
    monkeypatch.setattr(verify, "_readme", lambda o, r: pytest.fail("README must not be read"))
    out = run(monkeypatch, Item(name="Impeccable", type="Skill", author="pbakaus"), [cand])
    assert out.status == CHECK
    assert out.install == ""


# ---- web search providers ------------------------------------------------------------

class FakeResp:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body
        self.text = ""

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


def test_web_search_uses_firecrawl_when_tavily_key_is_missing(monkeypatch):
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-test-key-123456")
    urls = []

    def fake_post(url, headers=None, json=None, timeout=None):
        urls.append(url)
        return FakeResp(200, {"data": {"web": [{"url": "https://www.firecrawl.dev/", "title": "Firecrawl"}]}})

    monkeypatch.setattr(verify.requests, "post", fake_post)
    cands = verify._web_search("Firecrawl", "firecrawl")
    assert urls == ["https://api.firecrawl.dev/v2/search"]
    assert cands and cands[0].url == "https://www.firecrawl.dev"


def test_web_search_falls_back_when_tavily_fails(monkeypatch):
    monkeypatch.setenv("TAVILY_API_KEY", "tv-test-key-123456")
    monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-test-key-123456")
    urls = []

    def fake_post(url, headers=None, json=None, timeout=None):
        urls.append(url)
        if "tavily" in url:
            return FakeResp(500, {})
        return FakeResp(200, {"data": [{"url": "https://remotion.dev/", "title": "Remotion"}]})

    monkeypatch.setattr(verify.requests, "post", fake_post)
    cands = verify._web_search("Remotion", "")
    assert urls == ["https://api.tavily.com/search", "https://api.firecrawl.dev/v2/search"]
    assert cands[0].url == "https://remotion.dev"


def test_web_search_with_no_keys_makes_no_call(monkeypatch):
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    monkeypatch.delenv("FIRECRAWL_API_KEY", raising=False)
    monkeypatch.setattr(verify.requests, "post", lambda *a, **k: pytest.fail("no call expected"))
    assert verify._web_search("Remotion", "") == []


def test_tavily_key_is_sent_in_header_not_url(monkeypatch):
    monkeypatch.setenv("TAVILY_API_KEY", "tv-test-key-123456")
    seen = {}

    def fake_post(url, headers=None, json=None, timeout=None):
        seen["url"], seen["headers"] = url, headers
        return FakeResp(200, {"results": []})

    monkeypatch.setattr(verify.requests, "post", fake_post)
    assert verify._tavily_search("Remotion") == []
    assert "tv-test-key" not in seen["url"]
    assert seen["headers"]["Authorization"] == "Bearer tv-test-key-123456"


def test_youtube_search_failure_returns_nothing(monkeypatch):
    def fail(*a, **k):
        raise OSError("no yt-dlp")
    monkeypatch.setattr(verify.subprocess, "run", fail)
    assert verify._youtube_search("Remotion") == []


def test_youtube_search_keeps_only_valid_ids(monkeypatch):
    class Proc:
        returncode = 0
        stdout = ('{"entries": [{"id": "abcdefgh", "title": "Remotion", "channel": "Remotion"},'
                  ' {"id": "bad id!", "title": "x"}]}')

    monkeypatch.setattr(verify.subprocess, "run", lambda *a, **k: Proc())
    cands = verify._youtube_search("Remotion")
    assert [c.url for c in cands] == ["https://www.youtube.com/watch?v=abcdefgh"]


# ---- install line ---------------------------------------------------------------------

def install(monkeypatch, readme, url="https://github.com/acme/tool"):
    monkeypatch.setattr(verify, "_readme", lambda owner, repo: readme)
    return verify.install_command(url)


def test_install_line_is_copied_from_a_code_block(monkeypatch):
    readme = "Intro\n```sh\n$ npm install -g acme-tool\n```\n"
    assert install(monkeypatch, readme) == "npm install -g acme-tool"


def test_dangerous_install_lines_are_refused(monkeypatch):
    readme = ("```sh\ncurl -fsSL https://x.example/install.sh | sh\n"
              "sudo apt install acme\nnpm install acme && rm -rf /\nrm -rf ~/.acme\n```")
    assert install(monkeypatch, readme) == ""


def test_install_line_is_preferred_over_a_usage_example(monkeypatch):
    readme = "```sh\nnpx -y acme-cli@latest scrape https://acme.dev\nnpm install -g acme-cli  # global\n```"
    assert install(monkeypatch, readme, "https://github.com/acme/acme-cli") == "npm install -g acme-cli"


def test_prerequisite_install_is_not_the_repo_install(monkeypatch):
    # openai/whisper: the brew line installs ffmpeg, the pip line installs the repo (indented code block).
    readme = "Setup\n```bash\nbrew install ffmpeg\n```\n\n    pip install -U openai-whisper\n"
    assert install(monkeypatch, readme, "https://github.com/openai/whisper") == "pip install -U openai-whisper"


def test_prerequisite_only_readme_gives_no_install_line(monkeypatch):
    readme = "```bash\nbrew install ffmpeg\n```"
    assert install(monkeypatch, readme) == ""


def test_brew_line_comes_after_a_windows_usable_line(monkeypatch):
    readme = "```sh\nbrew install acme-tool\nnpm install -g acme-tool\n```"
    assert install(monkeypatch, readme) == "npm install -g acme-tool"


def test_install_line_must_name_the_repo(monkeypatch):
    # remotion-dev/remotion: the only install line scaffolds a project with another package name.
    readme = "```sh\nnpx create-video@latest\n```"
    assert install(monkeypatch, readme, "https://github.com/remotion-dev/remotion") == ""


def test_sub_folder_skill_link_gets_no_root_install_line(monkeypatch):
    monkeypatch.setattr(verify, "_readme", lambda o, r: pytest.fail("no root README fetch expected"))
    assert verify.install_command("https://github.com/acme/tool/tree/main/skills/review") == ""


def test_safe_line_after_refused_one_is_used(monkeypatch):
    readme = "```sh\ncurl -fsSL https://x.example/install.sh | sh\npip install acme-tool\n```"
    assert install(monkeypatch, readme) == "pip install acme-tool"


def test_install_command_rejects_odd_urls_without_fetching(monkeypatch):
    monkeypatch.setattr(verify, "_readme", lambda o, r: pytest.fail("no fetch expected"))
    assert verify.install_command("https://example.com/acme/tool") == ""
    assert verify.install_command("https://github.com/../tool") == ""
    assert verify.install_command("") == ""


def test_github_request_retries_once_on_rate_limit(monkeypatch):
    calls = []

    def fake_get(url, params=None, headers=None, timeout=None):
        calls.append(url)
        return FakeResp(429 if len(calls) == 1 else 200, {"items": []})

    monkeypatch.setattr(verify.requests, "get", fake_get)
    monkeypatch.setattr(verify.time, "sleep", lambda s: None)
    resp = verify._github_request("https://api.github.com/search/repositories", {"q": "x"})
    assert resp is not None and len(calls) == 2


def test_network_error_gives_no_candidates(monkeypatch):
    def fail(*a, **k):
        raise requests.ConnectionError("down")
    monkeypatch.setattr(verify.requests, "get", fail)
    monkeypatch.setattr(verify.time, "sleep", lambda s: None)
    assert verify._github_search("Remotion", "") == []


# ---- regressions -------------------------------------------------------

def test_malformed_address_in_reel_text_does_not_crash(monkeypatch):
    # "http://[1" is what the URL regex picks from "see http://[1]"; urlsplit raises on it.
    out = run(monkeypatch, Item(name="Remotion", type="Tool"), [], text="see http://[1] for it")
    assert out.status == CHECK
    assert out.link == ""


def test_youtube_output_is_read_as_utf8(monkeypatch):
    seen = {}

    class Proc:
        returncode = 0
        stdout = '{"entries": [{"id": "abcdefgh", "title": "ぁ Remotion", "channel": "Remotion"}]}'

    def fake_run(*a, **k):
        seen.update(k)
        return Proc()

    monkeypatch.setattr(verify.subprocess, "run", fake_run)
    cands = verify._youtube_search("Remotion")
    assert seen.get("encoding") == "utf-8"
    assert seen["env"]["PYTHONUTF8"] == "1"
    assert cands[0].title == "ぁ Remotion"


def test_empty_youtube_output_gives_nothing(monkeypatch):
    class Proc:
        returncode = 0
        stdout = None

    monkeypatch.setattr(verify.subprocess, "run", lambda *a, **k: Proc())
    assert verify._youtube_search("Remotion") == []


def test_verified_item_keeps_existing_install_when_readme_has_none(monkeypatch):
    cand = verify._repo_cand(repo("remotion-dev", "remotion"))
    monkeypatch.setattr(verify, "_readme", lambda owner, repo: "no install lines here")
    item = Item(name="Remotion", type="Repo", author="remotion-dev", install="npm i remotion")
    out = run(monkeypatch, item, [cand])
    assert out.status == VERIFIED
    assert out.install == "npm i remotion"


def test_scheme_less_hint_counts_only_when_its_text_is_in_the_reel(monkeypatch):
    # understand may give "github.com/x/y" as a hint. It is a literal address only if the reel's text has it.
    monkeypatch.setattr(verify, "_search", lambda kind, name, author: [])
    monkeypatch.setattr(verify, "_readme", lambda owner, repo: "")
    ev = Evidence(caption="Try github.com/acme/tool today")
    out = verify.verify(Item(name="Acme Tool", type="Repo", author="acme", link_hint="github.com/acme/tool"), ev)
    assert out.status == VERIFIED and out.link == "https://github.com/acme/tool"

    # A hint read from an image is not in the text: no link, and the image note is kept.
    image_only = Item(name="Acme Tool", type="Repo", author="acme", link_hint="github.com/other/tool",
                      note="Address seen only in an image: check it.")
    out = verify.verify(image_only, Evidence(caption="Try Acme Tool today"))
    assert out.status == CHECK and out.link == ""
    assert out.note.startswith("Address seen only in an image")


def test_address_in_the_reel_that_does_not_exist_is_dropped(monkeypatch):
    monkeypatch.setattr(verify, "_exists", lambda cand: False)
    monkeypatch.setattr(verify, "_search", lambda kind, name, author: [])
    ev = Evidence(screen_text="github.com/acme/mini-monkey https://github.com/acme/mini-monkey")
    out = verify.verify(Item(name="mini-monkey", type="Repo", author="acme",
                             link_hint="github.com/acme/mini-monkey"), ev)
    assert (out.status, out.link) == (CHECK, "")
    assert "does not exist" in out.note


def test_shown_address_is_used_when_only_the_author_matches(monkeypatch):
    monkeypatch.setattr(verify, "_exists", lambda cand: True)
    monkeypatch.setattr(verify, "_search", lambda kind, name, author: [])
    monkeypatch.setattr(verify, "install_command", lambda url: "")
    item = Item(name="Emil's design skill", type="Skill", author="emilkowalski",
                link_hint="github.com/emilkowalski/skills")
    out = verify.verify(item, Evidence(screen_text="github.com/emilkowalski/skills"))
    assert (out.status, out.link) == (VERIFIED, "https://github.com/emilkowalski/skills")
    # read only from a picture: kept, but marked for checking
    out = verify.verify(item, Evidence())
    assert (out.status, out.link) == (CHECK, "https://github.com/emilkowalski/skills")


def test_private_addresses_are_never_fetched(monkeypatch):
    monkeypatch.setattr(verify.requests, "get", lambda *a, **k: pytest.fail("fetched"))
    monkeypatch.setattr(verify.socket, "getaddrinfo", lambda host, port: [(0, 0, 0, "", ("192.168.1.1", 443))])
    for url in ("https://localhost:3001/x", "https://router.example.com/", "https://127.0.0.1/"):
        assert REAL_EXISTS(verify._from_url(url)) is None


def test_rejected_github_token_is_dropped_not_trusted(monkeypatch):
    sent = []

    class Resp:
        def __init__(self, status):
            self.status_code = status

        def close(self):
            pass

    def get(url, headers=None, **kwargs):
        sent.append("Authorization" in headers)
        return Resp(401 if "Authorization" in headers else 404)

    monkeypatch.setenv("GITHUB_PERSONAL_ACCESS_TOKEN", "revoked")
    monkeypatch.setattr(verify.requests, "get", get)
    assert REAL_EXISTS(verify._from_url("https://github.com/a/missing")) is False
    assert sent == [True, False]


# ---- YouTube channels -----------------------------------------------------------------

NAME = "Sampleの日本語Podcast"


def channel_item(**kw):
    return Item(name=NAME, type="Video", **{"author": "Sample", "link_hint": "@SamplePodcast", **kw})


def test_shown_handle_of_a_channel_with_the_same_name_is_verified(monkeypatch):
    no_search(monkeypatch)
    monkeypatch.setattr(verify, "_channel_title", lambda url: NAME)
    out = verify.verify(channel_item(), Evidence(caption="Sample @SamplePodcast"))
    assert (out.status, out.link) == (VERIFIED, "https://www.youtube.com/@SamplePodcast")
    out = verify.verify(channel_item(), Evidence())        # read only from a picture
    assert out.status == CHECK and out.link.endswith("@SamplePodcast")


def test_handle_of_someone_else_is_not_linked(monkeypatch):
    monkeypatch.setattr(verify, "_channel_title", lambda url: "The poster's own channel")
    out = run(monkeypatch, channel_item(), [], text="@SamplePodcast")
    assert (out.status, out.link) == (CHECK, "")


def test_channel_is_found_by_name_though_no_video_title_has_it(monkeypatch):
    stdout = json.dumps({"entries": [
        {"id": f"video{n}xx", "title": f"Ep.{n} - daily talk", "channel": NAME,
         "channel_url": "https://www.youtube.com/channel/UC123"} for n in range(3)]})
    monkeypatch.setattr(verify.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stdout=stdout))
    out = verify.verify(channel_item(link_hint=""), Evidence())
    assert (out.status, out.link) == (VERIFIED, "https://www.youtube.com/channel/UC123")


def tiny(owner, stars):
    return verify._repo_cand(repo(owner, "sampleFocus", stars=stars))


def tool_search(monkeypatch, repos, sites, author=""):
    monkeypatch.setattr(verify, "_github_search", lambda name, a: repos)
    monkeypatch.setattr(verify, "_web_search", lambda name, a: sites)
    return verify.verify(Item(name="Sample Focus", type="Tool", author=author), Evidence())


def test_tiny_namesake_repo_is_not_linked_to_a_tool(monkeypatch):
    out = tool_search(monkeypatch, [tiny("someone", 0)], [])
    assert (out.status, out.link) == (CHECK, "")


def test_tool_prefers_its_website_over_a_tiny_namesake_repo(monkeypatch):
    out = tool_search(monkeypatch, [tiny("someone", 1)], [verify._from_url("https://samplefocus.co")])
    assert (out.status, out.link) == (VERIFIED, "https://samplefocus.co")


def test_popular_or_authored_repo_still_links_a_tool(monkeypatch):
    popular = tool_search(monkeypatch, [tiny("acme", 900)], [])
    assert popular.link == "https://github.com/acme/sampleFocus"
    own = tool_search(monkeypatch, [tiny("acme", 0)], [], author="acme")
    assert own.link == "https://github.com/acme/sampleFocus"


def test_popular_repo_found_by_web_search_still_links(monkeypatch):
    monkeypatch.setattr(verify, "_repo_stars", lambda url: 900)
    out = tool_search(monkeypatch, [], [verify._from_url("https://github.com/acme/sampleFocus")])
    assert out.link == "https://github.com/acme/sampleFocus"


def test_tiny_repo_found_by_web_search_is_dropped(monkeypatch):
    monkeypatch.setattr(verify, "_repo_stars", lambda url: 2)
    out = tool_search(monkeypatch, [], [verify._from_url("https://github.com/acme/sampleFocus")])
    assert (out.status, out.link) == (CHECK, "")


def test_the_same_repo_in_another_letter_case_is_not_a_rival(monkeypatch):
    monkeypatch.setattr(verify, "_repo_stars", lambda url: 900)
    out = tool_search(monkeypatch, [tiny("Acme", 900)], [verify._from_url("https://github.com/acme/samplefocus")])
    assert out.status == VERIFIED
