"""Exercise an installed CLI on saved files, with no imported contracts modules."""
from copy import deepcopy
from hashlib import sha256
from itertools import product
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
TABLE = ROOT / "examples/reserve/graph.json"
SAMPLES = ROOT / "examples/reserve"
CLI = Path(sys.executable).with_name("contracts")


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def independent_edges(data):
    # Enumerate feasible pairs directly, including both orders of the two accepted keys.
    assert data["revision"] == 1
    entries = {(tuple(row["before"]), row["action"]["key"], row["action"]["units"]): row
               for row in data["transitions"]}
    assert len(entries) == len(data["transitions"]) == 48
    states = {(a, b) for a, b in product(range(3), repeat=2) if a + b <= 3}
    assert len(states) == 8
    for state, key, n in product(states, ("A", "B"), (1, 2, 4)):
        row = entries[state, key, n]
        accepted = dict(zip("AB", state))
        free = 3 - sum(state)
        first = not accepted[key] and free >= n
        if first:
            accepted[key] = n
            free -= n
        rule = ("REQ-3" if not accepted[key] else "REQ-2" if accepted[key] != n
                else "REQ-1" if first else "INV-1")
        reply = {"REQ-3": "insufficient", "REQ-2": "conflict"}.get(rule, "reserved")
        assert row["rule"] == rule and row["reply"] == reply
        assert row["after"] == list(accepted.values()) and row["available"] == free
        assert row["emitted"] == ([key] if first else [])
        assert tuple(row["after"]) in states
    first = entries[(0, 0), "A", 4]
    second = entries[tuple(first["after"]), "A", 1]
    assert first["reply"] == "insufficient" and second["reply"] == "reserved"
    return len(entries), [first["reply"], second["reply"]]


def verify(root):
    original = root / "table.json"
    shutil.copyfile(TABLE, original)
    data = json.loads(original.read_bytes())
    count, shortage = independent_edges(data)

    def call(*args, expected=0, command="graph"):
        proc = subprocess.run([CLI, command, *args], cwd=root, capture_output=True, timeout=30)
        assert not proc.stderr and proc.returncode == expected, (proc.stderr, proc.stdout[-600:])
        report = json.loads(proc.stdout)
        assert report["local"] and not report["executed"] and not report["code_checked"]
        assert not report["ci_eligible"]
        if command == "graph":
            assert report["method"] == "finite-graph" and report["subject"] == "graph"
        return report

    def save(name, value):
        path = root / (name + ".json")
        path.write_text(json.dumps(value))
        return path

    assert list(root.iterdir()) == [original]
    control = call(original, "--controls")
    assert control["inputs"]["artifact"] == digest(original)
    assert control["status"] == "satisfied" and control["coverage"]["matched"] == count
    assert control["score"] == dict(matched=4, total=4)
    seen, pairs = set(), {}
    for case, status in (("control", "satisfied"), ("missing", "unknown"),
                         ("changed_meaning", "violated"), ("new_revision", "stale")):
        pair = control["pairs"][case]
        assert pair["matched"] and len(pair["runs"]) == 2
        pairs[case] = []
        for i, record in enumerate(pair["runs"], 1):
            assert record["run"] not in seen and record["number"] == i and record["case"] == case
            seen.add(record["run"])
            assert record["revision"] == control["revision"] and record["session"] == control["run"]
            assert all(record[k] == control[k] for k in ("method", "subject", "scope"))
            result = record["result"]
            assert result["status"] == status
            pairs[case].append(status)
            if case == "missing":
                assert result["trace"] == ["A2", "B1", "B4"] and result["reason"] == "missing edge"
            if case == "changed_meaning":
                assert result["trace"] == ["A1", "A1"] and result["obligation"] == "INV-1"
                assert result["expected"] == [] and result["actual"] == ["A"]
    saved = save("saved", control)
    audit = call(original, "--controls", "--check", saved)
    assert audit["audited"] and audit["pairs"] == control["pairs"]
    changed = deepcopy(control)
    changed["pairs"]["control"]["runs"][1]["scope"] = "application"
    partial = call(original, "--controls", "--check", save("tampered", changed), expected=3)
    assert partial["score"] == dict(matched=3, total=4)
    rows = data["transitions"]
    failures = {}
    for name, value in (("initial", dict(data, initial=[1, 0])), ("missing", dict(data, transitions=rows[:-1])),
                        ("duplicate", dict(data, transitions=rows + [rows[0]])),
                        ("extra", dict(data, transitions=rows + [dict(rows[0], before=[4, 1])]))):
        result = call(save(name, value), expected=3)
        assert result["status"] == "unknown"
        failures[name] = result["reason"]
    assert len(set(failures.values())) == 4
    changed = deepcopy(data)
    for row in changed["transitions"]:
        if row["rule"] == "INV-1":
            row["emitted"] = [row["action"]["key"]]
    mutation = save("mutation", changed)
    witness = call(mutation, expected=1)
    assert witness["trace"] == ["A1", "A1"] and witness["actual"] == ["A"] and not witness["expected"]
    stale = call(mutation, "--controls", "--check", saved, expected=4)
    assert stale["score"] == dict(matched=0, total=4) and stale["changed"] == ["artifact"]
    assert call(save("other", dict(data, revision=2)), expected=4)["status"] == "stale"

    # A missing prefix forces a different witness, even with an unrelated invalid observation.
    incomplete = deepcopy(data)
    edges = incomplete["transitions"]
    edges.remove(next(r for r in edges if r["before"] == [0, 0] and r["action"] == dict(key="A", units=1)))
    next(r for r in edges if r["action"] == dict(key="B", units=4))["emitted"] = None
    repeat = next(r for r in edges if r["before"] == [1, 1] and r["action"] == dict(key="A", units=1))
    repeat["emitted"] = ["A"]
    alternative = call(save("incomplete", incomplete), expected=3)
    assert alternative["status"] == "unknown"
    assert [r["trace"] for r in alternative["counterexamples"]] == [["B1", "A1", "A1"]]

    # Produce both tables in a separate directory, then discard the sources before checking.
    models = {}
    with tempfile.TemporaryDirectory() as d:
        for ext in ("py", "ts"):
            source = Path(d) / ("reserve." + ext)
            shutil.copyfile(SAMPLES / source.name, source)
            report = call(source, "--requirements", SAMPLES / "requirements.json", command="expand")
            models[ext] = save("expanded-" + ext, report)
    before = {p: digest(p) for p in root.iterdir()}
    for model in models.values():
        projected = call(model, "--controls")
        assert projected["table"] == control["table"] and projected["score"] == control["score"]
    assert {p: digest(p) for p in root.iterdir()} == before and digest(original) == digest(TABLE)
    return dict(local=True, code_checked=False, executed=False, ci_eligible=False, inputs=control["inputs"],
                revision=control["revision"], method=control["method"], scope=control["scope"],
                coverage=control["coverage"], independent_edges=count, shortage=shortage,
                formats=["research", "expand-python", "expand-typescript"], pairs=pairs, distinct_runs=len(seen),
                score=control["score"], changed_scope=partial["score"], changed_artifact=stale["status"],
                incomplete_witness=alternative["counterexamples"][0]["trace"],
                structural=failures, first_difference={k: witness[k] for k in
                    ("obligation", "trace", "field", "expected", "actual")}, original_files_unchanged=True)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        print(json.dumps(verify(Path(directory)), indent=2))
