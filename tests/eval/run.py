"""Score the real pipeline against tests/eval/expected.json.

Makes real Groq, model and search calls; writes nothing to Notion.
Reels: one folder per reel (video.mp4 and info.json) in SCROLLSAVER_EVAL_REELS_DIR.
Add --no-caption to hide the captions, so only the screen and speech can name things.
Usage: .venv\\Scripts\\python.exe -m tests.eval.run [r001 r004 ...]
"""
import json
import sys
import tempfile
import time
from dataclasses import asdict
from pathlib import Path

import requests

from scrollsaver import config, keys, pipeline
from scrollsaver.models import Media, Post

HERE = Path(__file__).resolve().parent
RUNS = HERE / "runs"


def load_media(folder: Path, captions: bool = True) -> Media:
    info = json.loads((folder / "info.json").read_text(encoding="utf-8"))
    return Media(video=folder / "video.mp4", caption=(info.get("description") or "") if captions else "", uploader=info.get("uploader") or "")


def resolves(url: str) -> bool:
    try:
        r = requests.get(url, timeout=30, stream=True, headers={"User-Agent": "Mozilla/5.0"})
        return r.status_code not in (404, 410)
    except requests.RequestException:
        return False


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    config.setup_logging()
    expected = json.loads((HERE / "expected.json").read_text(encoding="utf-8"))["reels"]
    captions = "--no-caption" not in sys.argv   # without captions only the screen and speech can name things
    wanted = [a for a in sys.argv[1:] if not a.startswith("--")] or list(expected)
    runs = RUNS if captions else RUNS / "no-caption"
    runs.mkdir(parents=True, exist_ok=True)
    for name in wanted:
        started = time.time()
        try:
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
                result = pipeline.process(Post(id=name, url="", kind="upload"), Path(tmp),
                                          load_media(config.EVAL_REELS_DIR / name, captions))
        except Exception as error:  # noqa: BLE001 - one reel must not stop the run
            print(f"{name}: ERROR {type(error).__name__}: {config.redact(error)}", flush=True)
            continue
        data = {"seconds": round(time.time() - started), "model": result.model, "warnings": result.warnings,
                "items": [asdict(i) for i in result.items]}
        (runs / f"{name}.json").write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
        print(f"{name}: {len(result.items)} items, {data['seconds']} s, {result.model}", flush=True)
    score(expected if captions else {n: expected[n] for n in wanted}, runs)


def score(expected: dict, runs: Path = RUNS) -> None:
    found = total = links = dead = 0
    for name, resources in expected.items():
        path = runs / f"{name}.json"
        if not path.exists():
            continue
        items = json.loads(path.read_text(encoding="utf-8"))["items"]
        haystack = " | ".join(f"{i['name']} {i['link']}".casefold() for i in items)
        missed = [aliases[0] for aliases in resources if not any(a in haystack for a in aliases)]
        total += len(resources)
        found += len(resources) - len(missed)
        print(f"\n{name}: {len(resources) - len(missed)}/{len(resources)}" + (f"  missed: {missed}" if missed else ""))
        for i in items:
            link = keys.clean_url(i["link"])
            ok = ""
            if link:
                links += 1
                if not resolves(link):
                    dead += 1
                    ok = "  <-- DOES NOT RESOLVE"
            print(f"   {i['name']} | {i['type']} | {i['status']} | {link}{ok}")
    if total:
        print(f"\nTOTAL found {found}/{total} ({100 * found / total:.0f}%), links {links}, dead links {dead}")


if __name__ == "__main__":
    main()
