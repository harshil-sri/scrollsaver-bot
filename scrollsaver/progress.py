"""A live view of the backlog import: python -m scrollsaver.progress

It only reads the state database, so closing the window changes nothing.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
import sys
import time
from collections import Counter
from pathlib import Path

from . import backlog, config

REFRESH = 5.0
RECENT = 8
WIDTH = 100


def _clock(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts).strftime("%d %b %H:%M")


def _short(text: str, width: int = WIDTH) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= width else text[: width - 3] + "..."


def _json(db: sqlite3.Connection, key: str) -> dict:
    row = db.execute("select value from kv where key = ?", (key,)).fetchone()
    return json.loads(row[0]) if row else {}


def render(path: Path, now: float) -> list[str]:
    """The screen as lines of text."""
    if not Path(path).is_file():
        return ["No state database yet."]
    db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    try:
        run = _json(db, backlog.RUN_KEY)
        if not run:
            return ["No backlog import has been started."]
        done = db.execute("select post_id, outcome, detail, at from outcomes where at >= ? and outcome != 'other' "
                          "order by at desc, id desc", (run["started"],)).fetchall()
        states = dict(db.execute("select state, count(*) from jobs where source = 'backlog' group by state"))
        running = db.execute("select url from jobs where state = 'running' limit 1").fetchone()
        budget = _json(db, backlog.BUDGET_KEY)
        held = db.execute("select value from kv where key = ?", (backlog.HOLD_KEY,)).fetchone()
    finally:
        db.close()

    total = run["report"]["to_process"]
    today = dt.date.fromtimestamp(now).isoformat()
    used = budget.get("count", 0) if budget.get("date") == today else 0
    filled = min(40, round(40 * len(done) / total)) if total else 0
    lines = [
        f"Scroll Saver backlog   (import started {_clock(run['started'])})",
        "",
        f"[{'#' * filled}{'.' * (40 - filled)}]  {len(done)} of {total} finished",
        "  " + ("   ".join(f"{name}: {n}" for name, n in sorted(Counter(r[1] for r in done).items()))
                or "nothing finished yet"),
        f"  waiting in queue: {states.get('queued', 0)}",
        f"  downloads today: {used} of {budget.get('daily', backlog.DEFAULT_DAILY)}",
    ]
    if not states:
        lines.append("  The import is still reading captions; the queue is not filled yet.")
    if held and float(held[0]) > now:
        lines.append(f"  PAUSED until {_clock(float(held[0]))}")
    lines += ["", "Now working on: " + (running[0] if running else "nothing"), "", "Latest finished:"]
    lines += [_short(f"  {_clock(at)}  {outcome:<8} {post_id}  {detail}") for post_id, outcome, detail, at
              in done[:RECENT]] or ["  none yet"]
    return lines


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    os.system("title Scroll Saver progress" if os.name == "nt" else "true")
    try:
        while True:
            try:
                lines = render(config.DB_PATH, time.time())
            except (sqlite3.Error, ValueError, KeyError) as exc:
                lines = [f"Could not read progress, trying again: {exc}"]
            os.system("cls" if os.name == "nt" else "clear")
            print("\n".join(lines))
            print(f"\nUpdated {dt.datetime.now():%H:%M:%S}. Closing this window does not stop the bot.", flush=True)
            time.sleep(REFRESH)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
