"""Recheck the matrix and independently revoke one observation per story language."""
from contextlib import redirect_stdout
import json
from pathlib import Path
import sys
import tempfile
import unittest

from adapter_matrix import FILES, GROUPS, collect_in, run, summarize

STORIES = {"3.2": "dynamic", "3.3": "managed"}


def complete(report):
    # The CLI has already rechecked the raw archive and all language-specific values.
    if (report["group"] != "all" or report["status"] != "valid"
            or report["score"] != {"matched": 50, "total": 50}
            or set(report["languages"]) != set(FILES) or len(report["runs"]) != 2
            or len({item["run"] for item in report["runs"]}) != 2):
        return False
    for lang, result in report["languages"].items():
        if (result["status"], result["matched"], result["total"]) != ("valid", 5, 5):
            return False
        if lang not in GROUPS["base"]:
            if result["reproduced"] != {"matched": 2, "total": 2}:
                return False
            for item in report["runs"]:
                if item["boundaries"][lang]["status"] != "satisfied":
                    return False
    return True


def group_score(report, group):
    results = [report["languages"][lang] for lang in GROUPS[group]]
    return {key: sum(result[key] for result in results) for key in ("matched", "total")}


def replay_credits(report, lang):
    return [{variant: replay.get("credited")
             for variant, replay in item["replays"][lang].items()}
            for item in report["runs"]]


def negative_control(folder, report, group, lang):
    if report["languages"][lang]["status"] != "valid":
        return {"status": "unavailable", "reason": report["languages"][lang]["reason"]}
    # Each control starts from the same unmodified archive, including its claimed totals.
    damaged = json.loads((folder / "qualification.json").read_bytes())
    rows = damaged["runs"][1]["records"]
    row, = [r for r in rows if r["language"] == lang and r["case"] == "effect"]
    if row["steps"][-1].get("observation") is None:
        raise ValueError(f"{lang}: expected an intact effect observation")
    row["steps"][-1]["observation"] = None
    path = folder / "missing.json"
    path.write_text(json.dumps(damaged))
    checked = run("all", folder, folder / "negative.json", "--check", path)
    pair, = [p for p in checked["pairs"] if p["language"] == lang and p["case"] == "effect"]
    result = checked["languages"][lang]
    score = group_score(checked, group)
    credits = replay_credits(checked, lang)
    # Only the second pass lost the duplicate-event observation.
    expected = [{"duplicate-event": True, "ignore-conflict": True},
                {"duplicate-event": False, "ignore-conflict": True}]
    if (not checked["checked_saved"] or checked["status"] != "unknown" or not pair["errors"]
            or checked["score"] != {"matched": report["score"]["matched"] - 1, "total": 50}
            or score != {"matched": group_score(report, group)["matched"] - 1, "total": 15}
            or (result["status"], result["matched"], result["total"]) != ("unknown", 4, 5)
            or result["reproduced"] != {"matched": 1, "total": 2}
            or credits != expected or any(type(v) is not bool for row in credits for v in row.values())
            or any(checked["languages"][k] != report["languages"][k] for k in FILES if k != lang)):
        raise ValueError(f"{lang}: missing observation did not revoke exactly one pair and replay")
    return {"status": "satisfied", "score": checked["score"], "group_score": score,
            "reproduced": result["reproduced"], "pair": pair, "replay_credits": credits}


def story_checks(folder, report):
    stories = {}
    for story, group in STORIES.items():
        controls = {lang: negative_control(folder, report, group, lang) for lang in GROUPS[group]}
        score = group_score(report, group)
        passed = score == {"matched": 15, "total": 15} and all(
            item["status"] == "satisfied" for item in controls.values())
        stories[story] = {"group": group, "score": score, "controls": controls,
                          "status": "satisfied" if passed else "unknown"}
    return stories


def regression():
    tests = Path(__file__).resolve().parent
    # Some tests import helpers through the project's tests namespace.
    sys.path.insert(0, str(tests.parent))
    with redirect_stdout(sys.stderr):
        suite = unittest.defaultTestLoader.discover(str(tests))
        result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful() or result.skipped or not result.testsRun:
        raise RuntimeError("regression tests failed or skipped")
    return result.testsRun


def main():
    with tempfile.TemporaryDirectory() as temp:
        folder = Path(temp)
        report = collect_in("all", folder)
        stories = story_checks(folder, report)
    passed = complete(report) and all(item["status"] == "satisfied" for item in stories.values())
    tests_run = regression() if passed else 0
    score = report["score"]
    print(f"reserve/v1 {score['matched']}/{score['total']}", file=sys.stderr)
    for name, item in stories.items():
        print(f"Story {name} {item['score']['matched']}/15, {item['status']}", file=sys.stderr)
    print(json.dumps({"summary": summarize(report), "report": report, "stories": stories,
                      "negative_control": stories["3.2"]["controls"]["javascript"],
                      "tests_run": tests_run}, ensure_ascii=False))
    return 0 if passed else 3


if __name__ == "__main__":
    sys.exit(main())
