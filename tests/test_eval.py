import json
from pathlib import Path

from app.triage.symptoms import CATALOG
from eval.run import score


def test_score_counts_and_flags_urgent_misses():
    s = score([("a", {"chest_pain", "fever"}, {"fever", "cough"})])
    assert s["precision"] == 0.5 and s["recall"] == 0.5
    assert s["urgent_missed"] == [("a", "chest_pain")]


def test_examples_use_real_codes_and_cover_all_of_them():
    cases = [json.loads(x) for x in Path("eval/complaints.jsonl").read_text().splitlines()]
    used = {c for case in cases for c in case["symptoms"]}
    assert used <= set(CATALOG)
    assert set(CATALOG) - used <= {"cardiac_arrest"}
