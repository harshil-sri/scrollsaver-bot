"""Shared data types and fixed value lists. Every module uses these."""
from dataclasses import dataclass, field
from pathlib import Path

TYPES = ["Repo", "Skill", "Video", "Course", "Website", "Tool", "Tip", "Book", "Paper", "Program", "Internship"]
DOMAINS = ["Web dev", "UI and design", "AI and ML", "Computer vision", "Agents and Claude skills",
           "System design", "DSA and CS basics", "DevOps and tools", "Research and papers", "Study abroad",
           "Scholarships and programs", "Internships", "Career", "Video and content", "Productivity", "Other"]
VERIFIED, CHECK, TODO, NEEDS_SCREENSHOT = "Verified", "Check", "To-do (comment needed)", "Needs screenshot"
STATUSES = [VERIFIED, CHECK, TODO, NEEDS_SCREENSHOT]


@dataclass
class Post:
    id: str            # Instagram shortcode, or "upload-<hash>" for files sent to the bot
    url: str           # canonical address, "" for uploads
    kind: str = "reel"  # "reel" | "post" | "upload"


@dataclass
class Media:
    video: Path | None = None
    images: list[Path] = field(default_factory=list)  # photo posts, carousels, screenshots
    caption: str = ""
    uploader: str = ""


@dataclass
class Frame:
    path: Path
    time: float        # seconds into the video; image index for photos
    text: str = ""     # OCR result


@dataclass
class Evidence:
    caption: str = ""
    uploader: str = ""
    transcript: str = ""
    screen_text: str = ""
    images: list[Path] = field(default_factory=list)  # key frames sent to the model

    def all_text(self) -> str:
        return "\n".join([self.caption, self.transcript, self.screen_text])


@dataclass
class Item:
    name: str
    type: str = "Tool"                      # one of TYPES
    domains: list[str] = field(default_factory=list)   # from DOMAINS
    summary: str = ""
    link: str = ""
    install: str = ""
    status: str = CHECK                     # one of STATUSES
    deadline: str = ""                      # YYYY-MM-DD or ""
    comment_keyword: str = ""               # for "Comment X to get it" reels
    author: str = ""                        # repo owner, channel, publisher, if the reel shows it
    link_hint: str = ""                     # address or handle as written in the reel
    note: str = ""


@dataclass
class Result:
    post: Post
    items: list[Item] = field(default_factory=list)
    uploader: str = ""
    skip_reason: str = ""                   # set when the post holds no resource (meme etc.)
    warnings: list[str] = field(default_factory=list)  # shown to the user
    model: str = ""                         # which model answered
    analysis: str = ""                      # text to send back for the analyse command


@dataclass
class Saved:
    page_id: str
    name: str
    action: str        # "added" | "merged"
    status: str
    link: str = ""
    url: str = ""      # Notion page address


class DownloadError(Exception):
    """The post could not be fetched (removed, private, login required, rate limit)."""

    def __init__(self, message: str, *, retryable: bool = False, caption: str = ""):
        super().__init__(message)
        self.retryable = retryable   # True: try again later
        self.caption = caption       # whatever text was still readable


class QuotaExhausted(Exception):
    """Every model is out of free quota. The job must be queued, not dropped."""

    def __init__(self, message: str = "free quota used up", retry_after: float = 3600):
        super().__init__(message)
        self.retry_after = retry_after


class ModelUnavailable(Exception):
    """No model answered (all busy or unreachable). Retry soon."""
