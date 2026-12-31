"""Settings. Secrets come from user environment variables and are never logged."""
import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path

HOME = Path.home()
STATE_DIR = Path(os.environ.get("SCROLLSAVER_STATE_DIR") or HOME / ".local" / "state" / "scrollsaver")
WORK_DIR = STATE_DIR / "work"            # downloaded media, deleted after each job
DB_PATH = STATE_DIR / "state.db"
NOTION_FILE = STATE_DIR / "notion.json"  # id of the Resources database
OWNER_FILE = STATE_DIR / "owner"
LOG_FILE = STATE_DIR / "scrollsaver.log"

OWNER_ID_VAR = "SCROLLSAVER_OWNER_ID"    # your numeric Telegram id, copied to OWNER_FILE at the first start
# Optional: a folder that another downloader writes to. The backlog import waits while it is busy.
OTHER_DOWNLOADS_DIR = Path(os.environ.get("SCROLLSAVER_OTHER_DOWNLOADS_DIR") or STATE_DIR / "other-downloads")
# Internships are also appended to this Markdown file, if its folder exists.
INTERNSHIPS_INBOX = Path(os.environ.get("SCROLLSAVER_INTERNSHIPS_FILE") or STATE_DIR / "internships" / "inbox.md")
# Reels for tests/eval: one folder per reel with video.mp4 and info.json (from yt-dlp). Not in this repository.
EVAL_REELS_DIR = Path(os.environ.get("SCROLLSAVER_EVAL_REELS_DIR") or STATE_DIR / "eval-reels")

TELEGRAM_TOKEN_VAR = "SCROLLSAVER_HTTP_API_TOKEN"
NOTION_TOKEN_VAR = "NOTION_ACCESS_TOKEN"
NOTION_VERSION = "2022-06-28"
NOTION_PARENT_PAGE_ID = os.environ.get("SCROLLSAVER_NOTION_PAGE_ID") or ""  # the page that will hold the database
NOTION_DB_TITLE = "Resources"

# Tried in order. 503/timeout/404 moves to the next one; 429 on all of them means "quota".
GEMINI_MODELS = ["gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash", "gemini-3.5-flash-lite"]
OPENROUTER_VISION_MODELS = ["google/gemma-4-31b-it:free", "google/gemma-4-26b-a4b-it:free",
                            "nvidia/nemotron-3.5-super-vl:free"]
FREELLMAPI_URL = "http://127.0.0.1:3001/v1/chat/completions"
GROQ_WHISPER_MODEL = "whisper-large-v3"
LLM_TIMEOUT = 100

MAX_KEY_FRAMES = 20        # images sent to the model
IMAGE_LONG_EDGE = 1024
MAX_FRAMES = 150           # frames that get OCR
MAX_VIDEO_SECONDS = 600

SECRET_VARS = [TELEGRAM_TOKEN_VAR, NOTION_TOKEN_VAR, "GEMINI_API_KEY", "GROQ_API_KEY", "OPENROUTER_API_KEY",
               "FREELLMAPI_API_KEY", "GITHUB_PERSONAL_ACCESS_TOKEN", "TAVILY_API_KEY", "FIRECRAWL_API_KEY"]


def secret(name: str) -> str:
    """Return a key from the environment, or "" if it is not set."""
    return (os.environ.get(name) or "").strip()


def redact(text) -> str:
    """Remove secret values from text before it is logged or sent anywhere."""
    out = str(text)
    for name in SECRET_VARS:
        value = secret(name)
        if len(value) >= 8:
            out = out.replace(value, f"<{name}>")
    return out


class _Redacting(logging.Formatter):
    def format(self, record):
        return redact(super().format(record))


def setup_logging(console: bool = True) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    if root.handlers:
        return
    fmt = _Redacting("%(asctime)s %(levelname)s %(name)s: %(message)s")
    handlers = [RotatingFileHandler(LOG_FILE, maxBytes=2_000_000, backupCount=2, encoding="utf-8")]
    if console:
        handlers.append(logging.StreamHandler())
    for handler in handlers:
        handler.setFormatter(fmt)
        root.addHandler(handler)
    root.setLevel(logging.INFO)
    for noisy in ("urllib3", "PIL"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
