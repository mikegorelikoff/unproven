"""Check the installed graph CLI in isolation. No import from the verifier."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
TABLE = ROOT / "examples/reserve/graph.json"
CLI = Path(sys.executable).with_name("contracts")
SAMPLE = ROOT / "examples/reserve"
EXPECTED = {"reply", "stock", "event-count", "event-keys", "whole-journal", "reserve"}
JOURNAL = EXPECTED - {"reply", "stock"}


def verify(work):
    files = {}

    def add(name, value):
        path = work / name
        raw = value if isinstance(value, bytes) else json.dumps(value).encode()
        files[path] = sha256(raw).hexdigest()
        path.write_bytes(raw)
        return path

    def call(*args, expected=0, command="graph", cwd=work):
        proc = subprocess.run([CLI, command, *args], cwd=cwd, capture_output=True, timeout=30)
        assert not proc.stderr and proc.returncode == expected, (proc.stderr, proc.stdout[-600:])
        report = json.loads(proc.stdout)
        assert report["local"] and not any(report[k] for k in ("executed", "code_checked", "ci_eligible"))
        if command == "graph":
            assert report["subject"] == "graph" and report["method"] == "finite-graph"
            assert report["status"] == {0: "satisfied", 1: "violated", 3: "unknown", 4: "stale"}[expected]
        return proc.stdout if command == "expand" else report

    table = add("table.json", TABLE.read_bytes())
    original = call(table)
    archive = add("archive.json", original)
    assert set(original["goals"]) == EXPECTED
    assert all(v["status"] == "satisfied" for v in original["goals"].values())
    assert original["budget"] == dict(limit=48, total=48, checked=48, unchecked=[])
    assert call(table, "--max-edges", "48", "--check", archive)["audited"]

    manifest = original["assumptions"]
    narrow = deepcopy(manifest)
    narrow["premises"]["journal"] = "partition A"
    partition = add("partition.json", narrow)
    stale = call(table, "--assumptions", partition, "--check", archive, expected=4)
    assert set(stale["stale_goals"]) == JOURNAL and stale["changed_premises"] == ["journal"]
    current = call(table, "--assumptions", partition, expected=3)
    assert {k for k, v in current["goals"].items() if v["status"] == "unknown"} == JOURNAL
    assert current["goals"]["reply"]["status"] == "satisfied"
    assert current["goals"]["stock"]["status"] == "satisfied"
    edited = deepcopy(current)
    edited["goals"]["whole-journal"]["status"] = "satisfied"
    refused = call(table, "--assumptions", partition, "--check", add("edited.json", edited), expected=3)
    assert not refused.get("audited")

    cases = {}
    revisions = dict(complete=original["revision"], partition=current["revision"])
    for case in ("stub", "deleted", "hidden"):
        changed = deepcopy(manifest)
        if case == "stub":
            changed["premises"]["observer"] = "stub"
        elif case == "deleted":
            del changed["goals"]["event-count"]
        else:
            changed["goals"]["event-count"].remove("journal")
        path = add(case + ".json", changed)
        report = call(table, "--assumptions", path, "--controls", expected=3)
        assert report["score"] == dict(matched=0, total=4) and "pairs" not in report
        assert report["goals"]["reply"]["status"] == "satisfied"
        blocked = {k for k, v in report["goals"].items() if v["status"] == "unknown"}
        assert blocked == (JOURNAL if case == "stub" else JOURNAL - {"event-keys"})
        if case == "stub":
            assert "stub" in report["issues"]["observer"]
        else:
            assert report["replay_scope"] == "reserve/v1"
            assert call(table, "--assumptions", path, "--check", archive, expected=4)["replay_scope"] == "reserve/v1"
        cases[case] = sorted(blocked)
        revisions[case] = report["revision"]

    # Enumerate both remaining actions directly from the protected domain, not the report.
    suffix = [dict(before=[2, 1], action=dict(key="B", units=n), trace=["A2", "B1", f"B{n}"])
              for n in (2, 4)]
    changed = json.loads(table.read_bytes())
    rows = changed["transitions"]
    rows.reverse()
    last = next(r for r in rows if r["before"] == [2, 1] and r["action"] == dict(key="B", units=4))
    assert last["reply"] == "conflict"
    last["reply"] = "reserved"
    late = add("late.json", changed)
    for limit in (46, 47):
        partial = call(late, "--max-edges", str(limit), expected=3)
        revisions["limit-" + str(limit)] = partial["revision"]
        assert partial["budget"] == dict(limit=limit, checked=limit, total=48, unchecked=suffix[limit-46:])
        assert partial["coverage"]["matched"] == limit and partial["counterexamples"] == []
        assert all(g["status"] == "unknown" for g in partial["goals"].values())
    failure = call(late, expected=1)
    assert failure["trace"] == suffix[-1]["trace"] and failure["field"] == "reply"
    assert failure["expected"] == "conflict" and failure["actual"] == "reserved"
    next(r for r in rows if r["before"] == [1, 0] and r["rule"] == "INV-1")["emitted"] = ["A"]
    early = call(add("early.json", changed), "--max-edges", "47", expected=3)
    assert [r["trace"] for r in early["counterexamples"]] == [["A1", "A1"]]

    revisions.update(late=failure["revision"], early=early["revision"])

    def expand_copy(ext):
        # The graph is bound to the exact report bytes, including source paths.
        with tempfile.TemporaryDirectory() as sources:
            name = "reserve." + ext
            for file in (name, "requirements.json"):
                (Path(sources) / file).write_bytes((SAMPLE / file).read_bytes())
            return call(name, "--requirements", "requirements.json", command="expand", cwd=sources)

    models = []
    for ext in ("py", "ts"):
        model = expand_copy(ext)
        assert model == expand_copy(ext)
        models.append(add(ext + ".json", model))
    for model in models:
        complete = call(model)
        revisions[model.stem] = complete["revision"]
        assert complete["goals"] == original["goals"]
        assert call(model, "--max-edges", "47", expected=3)["budget"] == partial["budget"]
        assert call(model, "--assumptions", partition, expected=3)["goals"] == current["goals"]
        altered = json.loads(model.read_bytes())
        last = next(r for r in altered["table"] if r["witness"] == suffix[-1]["trace"])
        assert last["reply"] == "conflict"
        last["reply"] = "reserved"
        broken = add("late-" + model.name, altered)
        assert call(broken, "--max-edges", "47", expected=3)["counterexamples"] == []
        assert call(broken, expected=1)["trace"] == suffix[-1]["trace"]
    assert files == {p: sha256(p.read_bytes()).hexdigest() for p in work.iterdir()}
    return dict(local=True, executed=False, code_checked=False, ci_eligible=False, control_inputs=original["inputs"],
                revisions=revisions, limited_inputs=partial["inputs"],
                formats=["research", "expand-python", "expand-typescript"], unresolved=cases,
                stale_goals=stale["stale_goals"], independent_reply=current["goals"]["reply"]["status"],
                budget=partial["budget"], observed_after_full_check=failure["trace"],
                earlier_failure=early["counterexamples"][0]["trace"], original_files_unchanged=True)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        print(json.dumps(verify(Path(directory)), indent=2))
