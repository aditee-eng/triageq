"""Score the extractor on eval/complaints.jsonl. From the repo root: python -m eval.run [file]"""
import asyncio
import json
import os
import sys
from pathlib import Path

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite://")  # settings need these; unused here
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")
os.environ.setdefault("JWT_SECRET", "unused")

from app.config import settings  # noqa: E402
from app.extractor import ExtractorUnavailable, extract  # noqa: E402
from app.triage.symptoms import CATALOG  # noqa: E402


def score(results: list[tuple[str, set[str], set[str]]]) -> dict:
    """results: (complaint, expected codes, predicted codes)."""
    hit = sum(len(e & p) for _, e, p in results)
    expected = sum(len(e) for _, e, _ in results)
    predicted = sum(len(p) for _, _, p in results)
    urgent_missed = [
        (text, code) for text, e, p in results for code in sorted(e - p) if CATALOG[code].level
    ]
    return {
        "precision": hit / predicted if predicted else 0.0,  # of the suggestions, how many were right
        "recall": hit / expected if expected else 0.0,  # of the true symptoms, how many were found
        "urgent_missed": urgent_missed,
    }


async def main() -> None:
    lines = Path(sys.argv[1] if len(sys.argv) > 1 else "eval/complaints.jsonl").read_text().splitlines()
    results, failed = [], 0
    for case in map(json.loads, lines):
        for attempt in range(3):
            try:
                predicted = await extract(case["complaint"])
            except ExtractorUnavailable as e:
                if str(e) in ("HTTP 401", "HTTP 403"):
                    raise SystemExit(f"Groq rejected the API key ({e}). Nothing was scored.")
                if attempt == 2:
                    failed += 1
                    print(f"FAILED ({e}): {case['complaint']}")
                else:
                    await asyncio.sleep(20)  # usually the free tier's rate limit
                continue
            results.append((case["complaint"], set(case["symptoms"]), set(predicted)))
            break
    if not results:
        raise SystemExit("No results. Is GROQ_API_KEY set?")

    s = score(results)
    print(f"model {settings.groq_model}: {len(results)} scored, {failed} failed")
    print(f"precision {s['precision']:.1%}  recall {s['recall']:.1%}")
    print(f"urgent symptoms missed: {len(s['urgent_missed'])}")
    for text, code in s["urgent_missed"]:
        print(f"  {code}: {text}")
    print("all mistakes:")
    for text, expected, predicted in results:
        if expected != predicted:
            print(f"  {text}\n    missed {sorted(expected - predicted)} extra {sorted(predicted - expected)}")


if __name__ == "__main__":
    asyncio.run(main())
