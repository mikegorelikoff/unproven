"""Independently inspect installed CLI bundles. Never retain session identifiers in evidence."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"
CLI = Path(sys.executable).with_name("contracts")
PLAN = json.loads((EXAMPLES / "study/plan.json").read_bytes())


def invoke(work, *argv, code=0):
    run = subprocess.run([CLI, *argv], cwd=work, capture_output=True, timeout=100)
    assert run.returncode == code and not run.stderr, (run.stderr, run.stdout[-500:])
    return json.loads(run.stdout)


def start(work, plan, name, code=0):
    file = work / (name + ".json")
    file.write_text(json.dumps(plan))
    return invoke(work, "study", file, "--examples", EXAMPLES, "--store", work / name, code=code)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def inspect_bundle(work, plan, name):
    report = start(work, plan, name)
    assert report["synthetic"] and report["paid_calls"] == 0 and not report["okr_measured"]
    assert report["baseline"] == "passed" and not report["ci_eligible"]
    store = work / name
    blind = json.loads((store / report["blind"]).read_bytes())
    key = json.loads((store / report["private_key"]).read_bytes())
    assert digest(dict(blind=blind, key=key)) == report["digest"]
    assert key["plan"] == plan and key["revision"] == report["revision"]
    assert set(blind) == {"submissions"}
    assert len(key["pairs"]) == len({p["pair"] for p in key["pairs"]}) == plan["pairs"]
    answers = {}
    groups = {"baseline": [], "contracts": []}
    prompts = {k: set() for k in groups}
    for item in blind["submissions"]:
        assert set(item) == {"id", "solution"} and item["id"] not in answers
        solution = item["solution"]
        if solution is not None:
            assert set(solution) == {"claimed_ready", "reply", "service"}
        answers[item["id"]] = solution
    assert len(answers) == 2 * plan["pairs"]
    for pair in key["pairs"]:
        assert sorted(s["arm"] for s in pair["order"]) == ["baseline", "contracts"]
        for row in pair["order"]:
            assert (answers.pop(row["id"]) is None) == (row["outcome"] != "submitted")
            assert 0 < row["elapsed_ns"]
            prompts[row["arm"]].add(row["prompt"])
            groups[row["arm"]].append(row)
    assert not answers and all(len(v) == 1 for v in prompts.values())
    assert prompts["baseline"] != prompts["contracts"]
    for arm, rows in groups.items():
        spend = 0
        for row in rows:
            execution = {"submitted":4, "error":2, "skipped":0, "timeout":3}[row["outcome"]]
            assert row["costs"] == dict(preparation=2, execution=execution, review=3, maintenance=1)
            spend += sum(row["costs"].values())
        assert spend == report["groups"][arm]["spent"]
    assert report["groups"]["baseline"] == dict(assigned=plan["pairs"], unsuccessful=0, spent=10*plan["pairs"])
    if plan["pairs"] == 3:
        assert [s["outcome"] for s in groups["contracts"]] == ["error","skipped","timeout"]
        assert report["groups"]["contracts"] == dict(assigned=3, unsuccessful=3, spent=23)
    else:
        assert report["groups"]["contracts"] == report["groups"]["baseline"]
    return {k:v for k,v in report.items() if k not in ("digest","blind","private_key")}


def verify(work):
    incomplete = dict(PLAN)
    del incomplete["interval"]
    rejection = start(work, incomplete, "missing", code=2)
    assert "interval" in rejection["reason"] and not (work / "missing").exists()
    main = inspect_bundle(work, PLAN, "main")
    interruptions = inspect_bundle(work, dict(PLAN, pairs=3, series="interruptions"), "interruptions")
    return dict(control=main, interruptions=interruptions, refused=rejection["reason"])


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        print(json.dumps(verify(Path(directory)), indent=2))
