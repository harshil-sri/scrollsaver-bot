"""Instagram post ids, link cleaning and the duplicate key."""
import re
from urllib.parse import unquote, parse_qsl, urlencode, urlsplit, urlunsplit

from .models import Post

_URL = re.compile(r"https?://[^\s<>\"'\\]+", re.I)
_POST = re.compile(r"^/(?:[^/]+/)?(reel|reels|p|tv)/([A-Za-z0-9_-]+)")
_TRACKING = {"igsh", "igshid", "si", "fbclid", "gclid", "ref", "ref_src", "feature", "img_index", "mc_cid", "mc_eid",
             "mcp_token"}                       # ManyChat: a signed token naming who got the link


def trim_url(url: str) -> str:
    """Drop punctuation that ends a sentence. A closing bracket stays when the address opened it."""
    while url and url[-1] in ".,;:!?)]}":
        pair = {")": "(", "]": "[", "}": "{"}.get(url[-1])
        if pair and url.count(pair) >= url.count(url[-1]):
            break
        url = url[:-1]
    return url


def find_urls(text: str) -> list[str]:
    return [trim_url(u) for u in _URL.findall(text or "")]


def instagram_post(url: str) -> Post | None:
    parts = urlsplit(url.strip())
    host = parts.netloc.lower().removeprefix("www.")
    if host not in ("instagram.com", "instagr.am"):
        return None
    if parts.path.startswith("/share/"):
        return None  # redirect link; download.resolve_share() follows it first
    match = _POST.match(parts.path)
    if not match:
        return None
    kind, code = match.groups()
    kind = "post" if kind == "p" else "reel"
    return Post(id=code, url=f"https://www.instagram.com/{'p' if kind == 'post' else 'reel'}/{code}/", kind=kind)


def clean_url(url: str) -> str:
    """Drop tracking parameters, fragments and trailing slashes; lower-case the host."""
    url = (url or "").strip()
    if not url:
        return ""
    if "://" not in url:
        url = "https://" + url
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if k.lower() not in _TRACKING and not k.lower().startswith("utm_")]
    route = parts.fragment if parts.fragment.startswith(("/", "!")) else ""   # "#/page" names another page
    return urlunsplit(("https", parts.netloc.lower(), parts.path.rstrip("/"), urlencode(query), route))


def name_key(name: str) -> str:
    """'name:' plus the name without case, spaces and punctuation (+ and # are kept: C++, C#)."""
    kept = "".join(c for c in (name or "").casefold() if c.isalnum() or c in "+#")
    return f"name:{kept}" if kept else ""


def link_key(link: str) -> str:
    url = clean_url(link)
    if not url:
        return ""
    parts = urlsplit(url)
    host = parts.netloc.removeprefix("www.").removeprefix("m.")
    segments = [s for s in parts.path.split("/") if s]
    query = dict(parse_qsl(parts.query))
    if host == "github.com" and len(segments) >= 2:
        # The same folder is shared as a/b or a%2Fb.
        segments = [s for s in unquote(parts.path).split("/") if s]
        repo = f"gh:{segments[0]}/{segments[1].removesuffix('.git')}".lower()
        # A folder or file inside a repo (for example one skill) is its own resource.
        if len(segments) > 4 and segments[2] in ("tree", "blob"):
            return repo + "/" + "/".join(segments[4:])
        return repo
    if host == "youtu.be" and segments:
        return f"yt:{segments[0]}"
    if host == "youtube.com":
        if segments[:1] == ["watch"] and query.get("v"):
            return f"yt:{query['v']}"
        if len(segments) >= 2 and segments[0] in ("shorts", "live", "embed"):
            return f"yt:{segments[1]}"
        if segments[:1] == ["playlist"] and query.get("list"):
            return f"ytpl:{query['list']}"
    tail = parts.path + (f"?{urlencode(sorted(query.items()))}" if query else "")
    return f"url:{host}{tail}" + (f"#{parts.fragment}" if parts.fragment else "")


def dedupe_key(link: str, name: str) -> str:
    return link_key(link) or name_key(name)
