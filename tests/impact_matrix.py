"""Reproduce the local change review using a separately installed contracts CLI."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
CLI = Path(sys.executable).with_name("contracts")


def digest(file):
    return sha256(file.read_bytes()).hexdigest()


def review(root):
    old = shutil.copytree(EXAMPLES / "acceptance", root / "old")
    new = shutil.copytree(EXAMPLES / "change", root / "new")
    build = root / "build"
    build.mkdir()
    for name in ("reserve.py", "reserve.ts", "requirements.json"):
        shutil.copyfile(EXAMPLES / "reserve" / name, build / name)
    py, ts = build / "reserve.py", build / "reserve.ts"
    proposed = Path(shutil.copyfile(new / "reserve.py", root / "proposed.py"))
    original = {p: digest(p) for p in root.rglob("*") if p.is_file()}

    def call(plan, program, *args, exit_code=0, command="impact"):
        result = subprocess.run([CLI, command, plan / "plan.json", program, *args],
                                cwd=root, capture_output=True, timeout=90)
        data = json.loads(result.stdout)
        assert not result.stderr and result.returncode == exit_code, (result.stderr, data.get("reason"))
        assert data["local"] and not data["ci_eligible"] and not data["code_checked"]
        assert data["owner_decision"]["status"] == "pending"
        if command == "impact":
            assert not data["decision_reused"] and data["code"]["status"] == "unknown"
        return data

    path = root / "first.json"
    first = call(old, py)
    path.write_text(json.dumps(first))
    original[path] = digest(path)
    second = call(new, proposed, "--previous", path, exit_code=4)
    other = call(old, ts)
    assert second["status"] == "stale" and second["current_status"] == "unknown"
    assert second["previous"]["revision"] == first["revision"]
    cause = ["requirement:REQ-3", "clause:REQ-3", "expected:A4,A1", "sample:A4,A1"]
    assert cause in second["previous"]["stale"]["sample:A4,A1"]["paths"]
    assert "clause:other" in second["previous"]["independent_local_only"]
    summary = {}
    seen = set()
    for report, program, folder, count in ((first, py, old, 4), (other, ts, old, 4), (second, proposed, new, 3)):
        plan = report["manifest"]
        v2 = folder == new
        inputs = plan["inputs"]
        assert inputs["artifact"] == digest(program) and inputs["plan"] == digest(folder / "plan.json")
        assert inputs["reference"] == digest(folder / "reserve.py")
        assert inputs["requirements"] == digest(folder / "requirements.json")
        assert inputs["inventory"] == digest(folder / "dependencies.json")
        score = report["repeatability"]
        assert (score["matched"], score["total"]) == (count, 4)
        assert score["method"] == "bounded-samples" and len(report["runs"]) == 2
        for run in report["runs"]:
            assert run["revision"] == report["revision"] and run["run"] not in seen
            seen.add(run["run"])
            packets = [json.loads(line) for line in run["wire"].splitlines()]
            assert all(p["run"] == run["run"] for p in packets)
            assert [p["trace"] for p in packets if p["type"] == "reset"] == [1, 2, 3, 4]
            observed = [p for p in packets if p["type"] == "observe"]
            assert len(observed) == 8
            denied, retry = observed[:2]
            assert denied["reply"] == "insufficient" and denied["facts"]["new.Stock"] == 3
            assert denied["events"] == [] and denied["facts"]["new.Units"] == 0
            assert retry["reply"] == ("conflict" if v2 else "reserved")
            assert retry["facts"]["new.Stock"] == (3 if v2 else 2)
            assert retry["facts"]["new.Units"] == (0 if v2 else 1)
            assert retry["events"] == ([] if v2 else ["A"])
            if v2:
                assert denied["facts"]["new.Rejected"] == retry["facts"]["old.Rejected"] == 4
                gap = plan["examples"]["A4,A4"][1]
                assert gap["status"] == "unknown" and "reply" not in gap and gap["reason"]
            else:
                assert observed[3]["reply"] == "insufficient"
        summary[plan["operation"] + "/" + score["language"]] = dict(
            revision=report["revision"], inputs=inputs, matched=count, total=4,
            outcomes={key: row["outcomes"] for key, row in score["pairs"].items()},
            expected=plan["examples"], runs=len(report["runs"]))

    saved = root / "audit.json"
    controls = {}
    for trial, count, code in (("mixed", 0, 4), ("duplicate", 0, 3), ("missing", 3, 3),
                               ("scope", 3, 3), ("method", 3, 3), ("intact", 4, 0)):
        archive = deepcopy(first)
        a, b = archive["runs"]
        if trial == "mixed":
            archive["runs"][1] = second["runs"][1]
        elif trial == "duplicate":
            archive["runs"][1] = a
        elif trial == "missing":
            del b["records"]["A4,A1"]
        elif trial in ("scope", "method"):
            b["records"]["A4,A1"][trial] = "wrong"
        saved.write_text(json.dumps(archive))
        audit = call(old, py, "--check", saved, exit_code=code)
        score = audit["repeatability"]
        assert (score["matched"], score["total"]) == (count, 4)
        controls[trial] = dict(status=audit["status"], matched=count, total=4)
    saved.write_text(json.dumps(second))
    assert call(new, proposed, "--check", saved, exit_code=3)["repeatability"] == second["repeatability"]
    for field, scope in (("links", "operation"), ("operations", "suite")):
        partial = shutil.copytree(old, root / field)
        deps = partial / "dependencies.json"
        value = json.loads(deps.read_bytes())
        if field == "links":
            del value["links"]["REQ-3"]
        else:
            del value[field]
        deps.write_text(json.dumps(value))
        result = call(partial, py, "--previous", path, exit_code=4)
        assert result["rerun"]["scope"] == scope and not result["previous"]["independent_local_only"]
        controls["missing_" + field] = result["rerun"]
    candidate = root / "changed.py"
    candidate.write_text(py.read_text().replace('state["stock"] -= units', 'state["stock"] -= units + 1'))
    wrong = call(old, candidate, "--previous", path, exit_code=4)
    assert wrong["previous"]["implementation_changed"] and not wrong["previous"]["changed_rules"]
    assert wrong["current_status"] == "violated"
    controls["body"] = wrong["current_status"]
    candidate.write_text(py.read_text().replace('def emit(**data):', 'def emit(**data):\n    pass'))
    edited = call(old, candidate, "--previous", path, exit_code=4)
    assert "observer" in edited["previous"]["changed_inputs"] and edited["current_status"] == "unknown"
    assert edited["repeatability"]["matched"] == 0
    controls["observer"] = dict(reason=edited["manifest"]["review_issue"], matched=0, total=4)
    candidate.write_text(candidate.read_text().replace('state["stock"] -= units', 'state["stock"] -= units + 1')
                         .replace('emit(type="close", run=run, ok=True)', 'raise RuntimeError("different revision")'))
    interrupted = call(old, candidate, exit_code=3)
    assert interrupted["status"] == "unknown" and interrupted["repeatability"]["matched"] == 0
    for run in interrupted["runs"]:
        step = run["records"]["A4,A1"]["steps"][1]
        assert step["status"] == "violated" and step["observed"]["new.Stock"] == 1
    controls["interrupted"] = dict(status=interrupted["status"], counterexample=step)
    extended = shutil.copytree(new, root / "extended") / "plan.json"
    extra = json.loads(extended.read_bytes())
    extra["coverage"]["traces"].append("A2,A2")
    extended.write_text(json.dumps(extra))
    incomplete = call(extended.parent, proposed, exit_code=3)["repeatability"]
    assert (incomplete["matched"], incomplete["total"]) == (3, 5)
    controls["unsupported_trace"] = dict(matched=incomplete["matched"], total=incomplete["total"])
    modified = shutil.copytree(build, root / "modified")
    (modified / "reserve.py").write_text(py.read_text().replace('if variant == "duplicate-event":', 'if False:'))
    base = call(old, build, "--cost-micros", "0", command="accept")
    variant = call(old, modified, "--cost-micros", "0", command="accept")
    combined = deepcopy(base)
    for key in ("samples", "records"):
        combined["runs"][1][key] = variant["runs"][1][key]
    saved.write_text(json.dumps(combined))
    nested = call(old, build, "--check", saved, exit_code=4, command="accept")
    assert nested["score"] == {"matched": 0, "total": 16}
    controls["accept_mixed_samples"] = nested["score"]
    base["runs"][1] = variant["runs"][1]
    saved.write_text(json.dumps(base))
    mismatch = call(old, build, "--check", saved, exit_code=4, command="accept")
    assert mismatch["score"] == {"matched": 0, "total": 16}
    controls["accept_mixed_builds"] = mismatch["score"]
    assert original == {p: digest(p) for p in original}
    return dict(local=True, ci_eligible=False, owner_decision="pending", code_checked=False,
                method="bounded-samples", scope="reserve control", distinct_runs=len(seen),
                versions=summary, stale_path=cause, controls=controls, original_files_unchanged=True)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as work:
        print(json.dumps(review(Path(work)), ensure_ascii=False, indent=2))
