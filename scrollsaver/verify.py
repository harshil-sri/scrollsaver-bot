"""Find a verified link and install line for one item.

A link comes only from an address literally present in the reel text, or from a search
result. Nothing comes from model memory. Search results and README text are untrusted data:
they are never run, and only the install line is copied, after checks.
"""
import dataclasses
import html
import ipaddress
import socket
import json
import logging
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import requests

from . import config, keys
from .models import CHECK, TODO, VERIFIED, Evidence, Item

log = logging.getLogger(__name__)

TIMEOUT = 20
MIN_TOOL_STARS = 50         # for a non-repo item, a searched repo below this is only a namesake
GITHUB_GAP = 2.0            # seconds between GitHub calls (search allows few per minute)
_last_github = [0.0]

# Normalised words that are too generic to trust without an author.
GENERIC = {"skills", "skill", "tool", "tools", "tip", "tips", "guide", "guides", "course", "website",
           "site", "app", "apps", "library", "template", "templates", "awesome", "example", "examples",
           "demo", "docs", "api", "cli", "starter", "boilerplate", "project", "projects", "code",
           "video", "videos", "book", "books", "paper", "papers", "program", "programs", "internship",
           "internships", "resource", "resources", "list", "design", "github", "youtube"}

# Host labels that say nothing about the product name.
TLD_LABELS = {"com", "org", "net", "io", "dev", "ai", "app", "sh", "co", "me", "tv", "so", "xyz", "gg",
              "www", "docs", "blog", "github", "youtube", "youtu"}

GITHUB_LOGIN = re.compile(r"^[A-Za-z0-9-]{1,39}$")
REPO_PART = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
YOUTUBE_ID = re.compile(r"^[A-Za-z0-9_-]{6,20}$")
HANDLE = re.compile(r"^@[\w.-]{3,30}$")
OG_TITLE = re.compile(r'<meta property="og:title" content="([^"]*)"')

# Install lines: copied verbatim, never run. Shell chaining, pipes, redirects and deletes are refused.
ALLOWED_INSTALL = re.compile(
    r"^(?:npm (?:i|install|add) |npx |pnpm (?:add|dlx) |yarn (?:add|dlx) |pip install |"
    r"uv (?:tool install|pip install|add) |cargo install |brew install |winget install |"
    r"go install |claude plugin |/plugin |git clone )")
FORBIDDEN_INSTALL = re.compile(
    r"[|&;`<>\r\n]|\$\(|\b(?:sudo|rm|rmdir|del|curl|wget|iex|eval|chmod|chown|mkfs|dd)\b|Invoke-",
    re.I)


@dataclass
class _Cand:
    url: str
    kind: str                       # "repo" | "video" | "web"
    names: list = field(default_factory=list)   # normalised names this hit can be known by
    title_names: list = field(default_factory=list)  # normalised page-title parts (web only)
    owner_text: str = ""            # owner login, channel, or host and path (for the author check)
    title: str = ""
    fork: bool = False
    stars: int = 0
    literal: bool = False           # found in the reel text itself


def _norm(text) -> str:
    """Lower case, letters and digits only ('Next.js' and 'nextjs' match). + and # are kept."""
    return "".join(c for c in str(text or "").casefold() if c.isalnum() or c in "+#")


def _is_generic(name: str) -> bool:
    n = _norm(name)
    return len(n) < 4 or n in GENERIC


def _clean_author(author: str) -> str:
    return str(author or "").strip().lstrip("@").strip()


def _author_ok(author: str, cand: _Cand) -> bool:
    a = _norm(author)
    if not a:
        return False
    hay = _norm(cand.owner_text)
    return a == hay or (len(a) >= 3 and a in hay)


def _level(name: str, author: str, cand: _Cand):
    """'exact', 'weak' or None (no relation to the item)."""
    n = _norm(name)
    if not n:
        return None
    author_ok = _author_ok(author, cand)
    if cand.kind == "channel":                       # only the full channel name counts
        if n not in cand.names:
            return None
        return "exact" if author_ok or not author else "weak"
    if cand.kind == "video":
        title = _norm(cand.title)
        if not title or n not in title:
            return None
        return "exact" if author_ok else "weak"      # a video name is only exact with its channel
    hits = [x for x in cand.names if x]              # repo names, or domain labels for a web page
    if n in hits:
        exact = True
    elif n in [x for x in cand.title_names if x]:
        return "weak"                                # an article titled after the thing is not the thing
    elif len(n) >= 4 and (any(n in x for x in hits + cand.title_names if x)
                          or (cand.title and n in _norm(cand.title))):
        return "weak"
    else:
        return None
    if exact and cand.fork:
        return "weak"                                # a fork is a lookalike
    if exact and author and not author_ok:
        return "weak"                                # wrong author: a lookalike
    return "exact" if exact else "weak"


def _from_url(url: str, title: str = ""):
    """Build a candidate from an address. None when it is not a usable web address."""
    try:
        parts = urlsplit(url.strip())
    except ValueError:                                # for example "http://[1" picked up from reel text
        return None
    host = parts.netloc.lower().removeprefix("www.")
    segs = [s for s in parts.path.split("/") if s]
    if not host:
        return None
    if host == "github.com" and len(segs) >= 2:
        owner, repo = segs[0], segs[1].removesuffix(".git")
        names = [_norm(repo), _norm(f"{owner}/{repo}")]
        if len(segs) > 4 and segs[2] in ("tree", "blob"):
            names.append(_norm(segs[-1]))            # a skill in a sub-folder
        return _Cand(url=keys.clean_url(url), kind="repo", names=names, owner_text=owner)
    if host in ("youtube.com", "youtu.be"):
        return _Cand(url=keys.clean_url(url), kind="video", title=title)
    labels = [_norm(x) for x in host.split(".") if x not in TLD_LABELS]
    segments = re.split(r"[|\-–—:·•]", title or "")
    title_names = [_norm(title)] + [_norm(s) for s in segments]
    return _Cand(url=keys.clean_url(url), kind="web", names=labels, title_names=title_names,
                 owner_text=f"{host}{parts.path} {title or ''}", title=title or "")


def _literal_cands(ev: Evidence) -> list:
    out = []
    for url in keys.find_urls(ev.all_text()):
        cand = _from_url(url)
        if cand:
            cand.literal = True
            out.append(cand)
    return out


# ---- network --------------------------------------------------------------------------

def _get_github(url: str, headers: dict, **kwargs):
    """GET from the GitHub API. A rejected token (expired or revoked) must not hide the answer: ask without it."""
    resp = requests.get(url, headers=headers, **kwargs)
    if resp.status_code == 401 and "Authorization" in headers:
        resp.close()
        log.warning("GitHub rejected the token; asking without it")
        resp = requests.get(url, headers={k: v for k, v in headers.items() if k != "Authorization"}, **kwargs)
    return resp


def _github_request(url: str, params: dict | None = None, accept: str = "application/vnd.github+json"):
    headers = {"Accept": accept, "User-Agent": "scrollsaver"}
    token = config.secret("GITHUB_PERSONAL_ACCESS_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    for attempt in (1, 2):                           # one retry on 403/429
        wait = GITHUB_GAP - (time.monotonic() - _last_github[0])
        if wait > 0:
            time.sleep(wait)
        _last_github[0] = time.monotonic()
        try:
            resp = _get_github(url, headers, params=params, timeout=TIMEOUT)
        except requests.RequestException as exc:
            log.warning("GitHub request failed: %s", config.redact(type(exc).__name__))
            return None
        if resp.status_code in (403, 429) and attempt == 1:
            time.sleep(3)
            continue
        if resp.status_code != 200:
            log.warning("GitHub returned HTTP %s", resp.status_code)
            return None
        return resp
    return None


def _repo_cand(r: dict):
    url = str(r.get("html_url") or "")
    name = str(r.get("name") or "")
    full = str(r.get("full_name") or "")
    owner = str((r.get("owner") or {}).get("login") or "")
    if not url or not name:
        return None
    return _Cand(url=keys.clean_url(url), kind="repo", names=[_norm(name), _norm(full)],
                 owner_text=owner, fork=bool(r.get("fork")), stars=int(r.get("stargazers_count") or 0))


def _github_search(name: str, author: str) -> list:
    queries = [f"{name} in:name"]
    if GITHUB_LOGIN.match(author or ""):
        rest = re.sub(re.escape(author), "", name, flags=re.I).strip()
        queries.append(f"user:{author} {rest} in:name".replace("  ", " ").strip())
    found, seen = [], set()
    for q in queries:
        resp = _github_request("https://api.github.com/search/repositories", {"q": q, "per_page": 10})
        if resp is None:
            continue
        try:
            items = resp.json().get("items") or []
        except (ValueError, AttributeError):
            continue
        for r in items:
            cand = _repo_cand(r) if isinstance(r, dict) else None
            if cand and cand.url not in seen:
                seen.add(cand.url)
                found.append(cand)
    return found


def _repo_stars(url: str) -> int:
    segs = [s for s in urlsplit(url).path.split("/") if s]
    if len(segs) < 2:
        return 0
    resp = _github_request(f"https://api.github.com/repos/{segs[0]}/{segs[1].removesuffix('.git')}")
    try:
        return int(resp.json().get("stargazers_count") or 0) if resp is not None else 0
    except (ValueError, AttributeError):
        return 0


def _readme(owner: str, repo: str) -> str:
    resp = _github_request(f"https://api.github.com/repos/{owner}/{repo}/readme", None,
                           accept="application/vnd.github.raw")
    return resp.text[:200_000] if resp is not None else ""


def _youtube_search(query: str) -> list:
    cmd = [sys.executable, "-m", "yt_dlp", "--ignore-config", "--flat-playlist", "-J", f"ytsearch5:{query}"]
    kwargs = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    # Titles are UTF-8. Without an explicit encoding, Windows decodes them as cp1252 and the reader dies.
    env = {**os.environ, "PYTHONUTF8": "1"}
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              env=env, timeout=90, **kwargs)
    except (subprocess.SubprocessError, OSError) as exc:
        log.warning("YouTube search failed: %s", config.redact(type(exc).__name__))
        return []
    if proc.returncode != 0:
        log.warning("YouTube search exited with %s", proc.returncode)
        return []
    try:
        data = json.loads(proc.stdout or "")
    except ValueError:
        return []
    cands, channels = [], {}
    for entry in (data.get("entries") or []) if isinstance(data, dict) else []:
        vid = str(entry.get("id") or "") if isinstance(entry, dict) else ""
        if not YOUTUBE_ID.match(vid):
            continue
        cands.append(_Cand(url=f"https://www.youtube.com/watch?v={vid}", kind="video",
                           owner_text=str(entry.get("channel") or entry.get("uploader") or ""),
                           title=str(entry.get("title") or "")))
        # The thing recommended is often the channel itself, whose video titles never contain its name.
        channel = str(entry.get("channel") or entry.get("uploader") or "")
        address = str(entry.get("channel_url") or entry.get("uploader_url") or "")
        if channel and address.startswith("https://www.youtube.com/"):
            channels[address] = _Cand(url=address, kind="channel", names=[_norm(channel)], owner_text=channel)
    return cands + list(channels.values())


def _post_json(url: str, headers: dict, body: dict):
    try:
        resp = requests.post(url, headers={**headers, "Content-Type": "application/json"},
                             json=body, timeout=TIMEOUT)
    except requests.RequestException as exc:
        log.warning("search request failed: %s", config.redact(type(exc).__name__))
        return None
    if resp.status_code != 200:
        log.warning("search returned HTTP %s from %s", resp.status_code, urlsplit(url).netloc)
        return None
    try:
        data = resp.json()
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _web_cands(rows) -> list:
    out = []
    for row in rows or []:
        if isinstance(row, dict) and row.get("url"):
            cand = _from_url(str(row["url"]), str(row.get("title") or ""))
            if cand:
                out.append(cand)
    return out


def _tavily_search(query: str):
    """None when the key is missing or the call failed; [] when nothing came back."""
    key = config.secret("TAVILY_API_KEY")
    if not key:
        return None
    data = _post_json("https://api.tavily.com/search", {"Authorization": f"Bearer {key}"},
                      {"query": query, "max_results": 5})
    if data is None:
        return None
    return _web_cands(data.get("results"))


def _firecrawl_search(query: str):
    key = config.secret("FIRECRAWL_API_KEY")
    if not key:
        return None
    data = _post_json("https://api.firecrawl.dev/v2/search", {"Authorization": f"Bearer {key}"},
                      {"query": query, "limit": 5})
    if data is None:
        return None
    rows = data.get("data") or []
    if isinstance(rows, dict):
        rows = rows.get("web") or []
    return _web_cands(rows)


def _web_search(name: str, author: str) -> list:
    query = f"{name} {author}".strip()
    found = _tavily_search(query)
    if not found:                                     # missing key, failed call, or no results
        found = _firecrawl_search(query)
    return found or []


def _search(kind: str, name: str, author: str) -> list:
    query = f"{name} {author}".strip()
    if kind in ("Repo", "Skill"):
        return _github_search(name, author)
    if kind == "Video":
        return _youtube_search(query)
    repos = _github_search(name, author) if kind == "Tool" else []   # open-source tools live on GitHub
    web = _web_search(name, author)
    known = {c.url.casefold(): c.stars for c in repos}
    for cand in web:                                  # a web search does not say how used a repo is
        if cand.kind == "repo" and _level(name, author, cand) and not _author_ok(author, cand):
            stars = known.get(cand.url.casefold())
            cand.stars = _repo_stars(cand.url) if stars is None else stars
    found = repos + web
    # Anyone can name a repo after a product, so for something that is not a repo or skill a searched
    # repo counts only when it is the author's or well used.
    return [c for c in found if c.kind != "repo" or c.stars >= MIN_TOOL_STARS or _author_ok(author, c)]


# ---- decision --------------------------------------------------------------------------

def _decide(name: str, author: str, cands: list):
    """Return (status, link, note) from the candidates."""
    judged = []
    for cand in cands:
        level = _level(name, author, cand)
        if level:
            judged.append((level, cand))
    if not judged:
        return CHECK, "", "No matching link found."

    def rank(item):
        level, cand = item
        return (level == "exact", _author_ok(author, cand), cand.literal, cand.stars)

    best_level, best = max(judged, key=rank)
    if best_level != "exact":
        return CHECK, best.url, "Weak match. Check the link."
    # A rival is another exact hit of the same kind (two repos, not a repo and its own website) with
    # comparable stars. A tiny repo that shares the name of a famous one is a lookalike, not a rival.
    rivals = {c.url for lvl, c in judged
              if lvl == "exact" and c.kind == best.kind and c.url.casefold() != best.url.casefold()
              and c.stars * 10 >= best.stars}
    if rivals:
        return CHECK, best.url, "Several equally good matches. Check which one is right."
    if _is_generic(name) and not _author_ok(author, best):
        return CHECK, best.url, "Generic name with no author. Check the link."
    return VERIFIED, best.url, ""


INSTALL_WORDS = re.compile(r"\b(?:install|add|clone|create|init|plugin)\b", re.I)
BREW_LINE = re.compile(r"^brew ")                # Mac only: used only when nothing else installs the repo


def _code_lines(text: str) -> list:
    """Lines of fenced code blocks and indented code (4 spaces or a tab), in README order."""
    out, fenced = [], False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
            continue
        if fenced or line.startswith(("    ", "\t")):
            out.append(line)
    return out


def _names_repo(cmd: str, repo: str) -> bool:
    """True when a word of the command is the repo name, or ends with it (owner/repo, pkg-repo, repo[extra])."""
    want = _norm(repo)
    if len(want) < 3:
        return False
    for word in cmd.split():
        base = re.split(r"[\[@=<>~!]", word.strip("\"'").lstrip("@"))[0]
        name = _norm(base)
        if name and (name == want or name.endswith(want)):
            return True
    return False


def install_command(repo_url: str) -> str:
    """One install line copied verbatim from the repo README, or "". Never runs anything.

    The line must install the repo itself: it has to name the repo (so a prerequisite such as
    "brew install ffmpeg" is not picked). Homebrew lines come last. A link into a sub-folder
    (a skill) gets "" because the root README describes something else.
    """
    try:
        parts = urlsplit((repo_url or "").strip())
    except ValueError:
        return ""
    segs = [s for s in parts.path.split("/") if s]
    if parts.netloc.lower().removeprefix("www.") != "github.com" or len(segs) != 2:
        return ""
    owner, repo = segs[0], segs[1].removesuffix(".git")
    if not (GITHUB_LOGIN.match(owner) and REPO_PART.match(repo)):
        return ""
    cmds = []
    for line in _code_lines(_readme(owner, repo)):
        cmd = re.sub(r"^(?:\$|>)\s+", "", line.strip())
        cmd = re.sub(r"\s+#\s.*$", "", cmd).strip()      # drop a trailing shell comment
        if (0 < len(cmd) <= 200 and ALLOWED_INSTALL.match(cmd) and not FORBIDDEN_INSTALL.search(cmd)
                and INSTALL_WORDS.search(cmd) and _names_repo(cmd, repo)):
            cmds.append(cmd)
    if not cmds:
        return ""
    return min(cmds, key=lambda c: bool(BREW_LINE.match(c)))   # first in README order, brew last


def _public_host(url: str) -> bool:
    """Reel text is untrusted: never fetch localhost, private or bare-IP addresses because a reel showed them."""
    host = (urlsplit(url).hostname or "").lower()
    if "." not in host or host.endswith((".local", ".localhost", ".internal", ".ts.net")):
        return False
    try:
        infos = socket.getaddrinfo(host, 443)
        return all(ipaddress.ip_address(info[4][0]).is_global for info in infos)
    except (OSError, ValueError):
        return False


def _exists(cand) -> bool | None:
    """True: the address answers. False: it is not there. None: could not tell."""
    parts = urlsplit(cand.url)
    segs = [s for s in parts.path.split("/") if s]
    url, headers = cand.url, {"User-Agent": "Mozilla/5.0"}
    if parts.netloc == "github.com" and len(segs) >= 2:
        url = f"https://api.github.com/repos/{segs[0]}/{segs[1].removesuffix('.git')}"
        token = config.secret("GITHUB_PERSONAL_ACCESS_TOKEN")
        headers = {"User-Agent": "scrollsaver", **({"Authorization": f"Bearer {token}"} if token else {})}
    elif not _public_host(url):
        return None
    try:
        response = _get_github(url, headers, timeout=TIMEOUT, stream=True)
        status = response.status_code
        response.close()
    except requests.RequestException:
        return None
    if status in (404, 410):
        return False
    return True if status < 400 else None


def _hint_cand(item: Item):
    """understand's link_hint ("github.com/x/y", maybe without a scheme) as a candidate, or None."""
    hint = (item.link_hint or "").strip()
    if not hint or hint.startswith("@"):
        return None
    cand = _from_url(hint if "://" in hint else "https://" + hint)
    if not cand:
        return None
    parts = urlsplit(cand.url)
    host, segs = parts.netloc.removeprefix("www."), [s for s in parts.path.split("/") if s]
    if "." not in host or (host == "github.com" and len(segs) < 2):
        return None                                   # a profile or a bare "github.com" is not the resource
    cand.literal = True
    return cand


def _channel_title(url: str) -> str:
    """The name on a YouTube channel page, or "" when there is no such page or it cannot be read."""
    try:
        response = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=TIMEOUT)
    except requests.RequestException:
        return ""
    found = OG_TITLE.search(response.text) if response.status_code == 200 else None
    return html.unescape(found.group(1)) if found else ""


def _handle_channel(item: Item, name: str) -> str:
    """The channel address for an "@handle" shown beside a channel's name. A handle may also belong to
    another site (often the poster's own), so the channel page must carry the item's name."""
    handle = (item.link_hint or "").strip()
    if item.type not in ("Video", "Website") or not HANDLE.match(handle):
        return ""
    url = f"https://www.youtube.com/{handle}"
    return url if _norm(_channel_title(url)) == _norm(name) else ""


def verify(item: Item, ev: Evidence) -> Item:
    """Return a copy of item with link, install and status filled in (see the module docstring)."""
    out = dataclasses.replace(item)
    if item.status == TODO or item.type == "Tip":
        return out                                    # to-dos get no link; tips need none
    name = (item.name or "").strip()
    if not name:
        out.status, out.link, out.note = CHECK, "", "No name to check."
        return out
    author = _clean_author(item.author)
    notes = []

    channel = _handle_channel(item, name)
    if channel:
        shown = item.link_hint.strip().lower() in ev.all_text().lower()
        out.status, out.link = (VERIFIED if shown else CHECK), channel
        if not shown:
            out.note = f"{out.note} Handle read from a picture. Check the channel.".strip()
        return out

    hint = _hint_cand(item)
    hint_exists = _exists(hint) if hint else None
    literal = _literal_cands(ev)
    if hint and hint_exists is False:
        notes.append("The address shown in the reel does not exist.")
        literal = [c for c in literal if c.url != hint.url]
        hint = None
    # The address shown for this item is the strongest evidence when it is really in the reel's text
    # and it belongs to this name or author. Read only from a picture, or unrelated: it needs a check.
    in_text = bool(hint) and (item.link_hint or "").strip().lower() in ev.all_text().lower()
    related = bool(hint) and (_author_ok(author, hint) or _level(name, author, hint) is not None)

    if hint and in_text and related and hint_exists:
        status, link, note = VERIFIED, hint.url, ""
    else:
        cands = list(literal)
        if not any(_level(name, author, c) == "exact" for c in cands):
            cands += _search(item.type, name, author)
        status, link, note = _decide(name, author, cands)
        chosen = next((c for c in cands if c.url == link), None)
        if chosen is not None and chosen.literal:     # typed in the reel, not returned by a search
            exists = _exists(chosen)
            if exists is False:
                status, link, note = _decide(name, author, [c for c in cands if c.url != link and not c.literal])
            elif exists is None:
                status, note = CHECK, "The address could not be opened. Check it."
        # Not verified by search: fall back to the shown address. One read only from a picture must also
        # answer, and a repo address must belong to this name or author (a model can misread it).
        if hint and status != VERIFIED and (in_text or (hint_exists and (related or hint.kind == "web"))):
            status, link = CHECK, hint.url
            note = "Address shown in the reel. Check it."
    if note:
        notes.append(note)
    out.status, out.link = status, link
    if notes:
        out.note = " ".join([out.note, *notes]).strip()
    if status == VERIFIED and urlsplit(link).netloc == "github.com":
        out.install = install_command(link) or out.install     # keep an install line already known
    return out
