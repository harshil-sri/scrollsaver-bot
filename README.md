# ScrollSaver

A Telegram bot that turns an Instagram reel into Notion entries.

Reels like "5 tools every developer needs" flash names on screen for half a second and hide the links. I send the reel to the bot, and it lists every tool, repo, course or article in it, looks for the real link and saves each one to a Notion database.

I built it for myself and use it. It has processed over 200 saved posts, most of them imported from my own backlog.

## How it works

```
Telegram link
  -> download          yt-dlp / gallery-dl, no login
  -> frames            ffmpeg scene changes + one frame every 0.25 s, near-duplicates dropped
  -> screen text       RapidOCR, on the PC
  -> speech            Whisper on Groq, segments that are probably not speech dropped
  -> one model call    Gemini with caption, transcript, screen text and up to 20 key frames -> JSON
  -> link check        plain code: GitHub, YouTube and web search
  -> Notion            one row per resource, repeats merged
  -> Telegram report   "remove 2" or "fix 2 <link>" corrects an entry
```

## Decisions worth explaining

**The model never decides that a link is right.** A link can only come from text shown in the reel or from a search result. Code then compares the name, and the author when the reel shows one. A clear match is saved as `Verified`, which means an automatic match and not a review. A weak match, or several similarly popular repos with the same name, is saved as `Check`, so I know what to look at myself. See [`verify.py`](scrollsaver/verify.py).

**A busy model does not stop the bot.** Requests go through a chain of Gemini models, then free vision models on OpenRouter, then a text-only local gateway. A model that is busy or times out is tried last for 15 minutes. See [`llm.py`](scrollsaver/llm.py).

**A job is not dropped when the models run out of quota.** It goes back to the queue. The bot first waited as long as the provider asked, so one exhausted model set an 18-hour pause on the backlog while another could still answer. The wait is now capped at an hour. If only the speech quota runs out, the reel is processed without a transcript and the report says so. See [`app.py`](scrollsaver/app.py).

**Reels are untrusted input.** Captions, speech, screen text, web pages and READMEs are passed to the model as data. Nothing in them is run, and install commands are copied as text only after a check that refuses pipes, chained commands and deletes.

## Evaluation

I wrote down what should be found in 11 real reels before tuning the extraction: 23 resources, in [`expected.json`](tests/eval/expected.json). [`run.py`](tests/eval/run.py) runs everything after the download on them, and counts a resource as found when one of its accepted names appears in an entry's name or link.

| Run | Reels | Found |
|---|---|---|
| Captions hidden, before the fix | 4 | 9 of 15 |
| Captions hidden, after the fix | 4 | 15 of 15 |
| With captions | 11 | 23 of 23 |

The first number is the useful one. With the caption hidden, the smaller backup models skipped names that were already in the transcript or the screen text. The fix was to make the model write down every name it sees (`mentions`) before it picks which ones are resources (`items`), and to say that lists of blogs and servers count.

These are single runs on a small set, and the 15 of 15 is on the same four reels I used to find the problem, so it shows that the fix worked and not how the bot does on every new reel. The links are not scored: those carry their own `Verified` or `Check` status.

The videos are not in this repository, because they belong to their creators.

## Running it

It runs on Windows with Python 3.12, and needs `ffmpeg` and `ffprobe` on the PATH. The login script needs PowerShell 7 (`pwsh`).

```powershell
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python -m pytest
```

Set the variables under "Needed" in [`.env.example`](.env.example) as user environment variables. The one-reel command needs only the Gemini and Groq keys.

```powershell
# one reel, printed to the terminal, nothing written to Notion
.venv\Scripts\python -m scrollsaver.pipeline "https://www.instagram.com/reel/..."

# the bot
.venv\Scripts\python -m scrollsaver.bot

# or, after stopping that one, start it at every login
pwsh -File scripts\install-task.ps1
```

The bot answers only the owner's Telegram account, and uses long polling, so no port is opened.

## Other parts

- [`backlog.py`](scrollsaver/backlog.py) imports the reels shared in one group chat from an Instagram data export, slowly and with a daily limit. It opens only that chat, and chat text is never sent to a model.
- [`analyze.py`](scrollsaver/analyze.py) handles `analyse <link>`: it reads a page or a repo, explains it and saves it.
- [`query.py`](scrollsaver/query.py) and [`skill/SKILL.md`](skill/SKILL.md) let a coding agent look up saved resources for the project it is working on, read only.

## About this repository

This is a cleaned copy of the private repository I develop in, so the history starts here. It is a rewrite of [my first version](https://github.com/harshil-sri/ScrollSaver): it reads the text on screen, saves every resource in a reel instead of one main subject, and checks the links.
