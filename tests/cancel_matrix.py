"""Run the installed CLI outside the project. Verify SQLite and both exported files."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from race_matrix import read_database

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
CLI = Path(sys.executable).with_name("contracts")


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def inspect_bundle(root, report):
    assert report["pairs"] == report["total_pairs"] == 4 and report["candidates"] == 8
    raw = (root / report["tasks"]).read_text()
    tasks = json.loads(raw)
    key = json.loads((root / report["key"]).read_text())
    canonical = json.dumps(tasks, sort_keys=True, separators=(",", ":")).encode()
    assert sha256(canonical).hexdigest() == key["tasks"] == report["digest"]
    assert key["preparation_ns"] > 0 and len(key["answers"]) == 8
    for word in ("satisfied", "violated", "control", "duplicate-event", "stale-read",
                 "ignore-before", "revision", "status", "verification_ns"):
        assert word not in raw
    for word in ("@", "/Users/", "/private/", "agent", "model", "mode", "secret", "token"):
        assert word not in (raw + json.dumps(key))
    seen = set()
    outcomes = {}
    for pair in tasks["pairs"]:
        case = pair["case"]
        assert case not in outcomes and len(pair["candidates"]) == 2
        outcomes[case] = {}
        for candidate in pair["candidates"]:
            assert set(candidate) == {"id", "observations"}
            identifier = candidate["id"]
            assert identifier not in seen
            seen.add(identifier)
            answer = key["answers"][identifier]
            assert answer["case"] == case and answer["verification_ns"] > 0
            assert len(answer["revision"]) == 64
            rows = candidate["observations"]
            if case == "retry":
                assert [r["step"] for r in rows] == [1, 2]
                assert [r["debits"] for r in rows] == [1, 1]
                observed = rows[1]["outbox"]
                healthy, faulty = 1, 2
            elif case == "overlap":
                assert len(rows) == 3 and rows[2]["debits"] == 1
                assert all([e[0] for e in r["schedule"]][:3] == ["read", "read", "release"]
                           for r in rows[:2])
                observed = [r["debits"] for r in rows[:2]]
                healthy, faulty = [1, 1], [2, 2]
            elif case == "cancel":
                assert rows[0]["schedule"][2] == "cancel"
                assert rows[1]["schedule"][-3:] == ["commit-ack", "cancel", "close"]
                observed = [r["stock"] for r in rows]
                healthy, faulty = [3, 2], [2, 2]
            else:
                assert case == "rule-change" and len(rows) == 2 and rows[0] == rows[1]
                assert rows[0]["schedule"] == ["A4", "A1"] and rows[0]["replies"][0] == "insufficient"
                observed = rows[0]["replies"][1]
                healthy, faulty = "conflict", "reserved"
            assert observed in (healthy, faulty)
            assert answer["status"] == ("satisfied" if observed == healthy else "violated")
            outcomes[case][answer["status"]] = observed
        assert set(outcomes[case]) == {"satisfied", "violated"}
    assert len(outcomes) == 4 and seen == set(key["answers"])
    return outcomes


def verify(root):
    examples = root / "synthetic@example.invalid"
    for folder in ("outbox", "change"):
        shutil.copytree(EXAMPLES / folder, examples / folder)
    service = examples / "outbox/reserve.py"
    original = {p: digest(p) for p in examples.rglob("*") if p.is_file()}

    def call(*args, expected=0):
        proc = subprocess.run([CLI, *args], cwd=root, capture_output=True, timeout=45)
        assert not proc.stderr and proc.returncode == expected, (proc.stderr, proc.stdout[-600:])
        data = json.loads(proc.stdout)
        assert data["local"] and not data["ci_eligible"] and not data["code_checked"]
        assert data["owner_decision"]["status"] == "pending"
        return data

    revisions, seen, cases = {}, set(), {}
    for name, options, code in (("normal", [], 0), ("ignored", ["--variant", "ignore-before"], 1),
                                ("lost", ["--variant", "lost-ack"], 3),
                                ("hidden", ["--deny-read", "outbox"], 3)):
        report = call("cancel", service, "--store", name, *options, expected=code)
        assert report["rule"]["status"] == "training-only" and report["delivery"]["status"] == "unknown"
        assert report["inputs"]["source"] == original[service] and report["automatic_retries"] == 0
        archive = root / (name + ".json")
        archive.write_text(json.dumps(report))
        audit = call("cancel", service, "--check", archive, *options, expected=code)
        assert audit["audited"] and audit["runs"] == report["runs"]
        revisions[name] = report["revision"]
        schedules = ["lost"] if name == "lost" else ["before", "after"]
        assert report["attempts"] == len(report["runs"]) == len(schedules)
        assert len(list((root / name).iterdir())) == len(schedules)
        cases[name] = []
        for run, schedule in zip(report["runs"], schedules, strict=True):
            record, result = run["record"], run["result"]
            plan = record["plan"]
            assert plan["schedule"] == schedule and plan["revision"] == revisions[name]
            assert plan["run"] not in seen
            seen.add(plan["run"])
            assert plan["key"] == "A" and plan["units"] == 1
            phases = [e["type"] for e in record["events"]]
            assert phases[:2] == ["begin", "staged"] and phases.count("cancel") == 1
            assert all(e[k] == plan[k] for e in record["events"] for k in ("run", "trace", "call", "tx"))
            data = read_database(root / name / (schedule + ".sqlite3"))
            count = int(schedule != "before" or name == "ignored")
            assert data["inventory"] == [dict(run=plan["run"], stock=3-count)]
            link = {k: plan[k] for k in ("run", "key", "tx", "call")}
            assert data["debits"] == [dict(link, id=1, units=1)] * count
            assert data["outbox"] == [dict(link, id=1, debit_tx=plan["tx"])] * count
            for table, rows in data.items():
                if name == "hidden" and table == "outbox":
                    assert "reason" in record["final"][table]
                    assert result["checks"]["outbox"]["status"] == "unknown"
                    assert result["checks"]["debit"]["status"] == "satisfied"
                else:
                    assert record["final"][table] == {"rows": rows}
            if name == "lost":
                assert phases[2:] == ["commit-requested", "cancel"]
                assert result["phase"] == result["boundary"] == result["status"] == "unknown"
            else:
                assert result["phase"] == schedule
                assert phases[-1] == "close"
                assert (phases.index("cancel") == 2) == (schedule == "before")
                assert result["boundary"] == ("commit" if count else "rollback")
            cases[name].append(dict(schedule=schedule, phase=result["phase"], boundary=result["boundary"],
                                    status=result["status"], stock=3-count, debits=len(data["debits"]),
                                    outbox=len(data["outbox"]), events=phases))
    baseline = root / "normal.json"
    changed = deepcopy(json.loads(baseline.read_text()))
    changed["runs"][0]["result"]["phase"] = "after"
    (root / "edit.json").write_text(json.dumps(changed))
    altered = call("cancel", service, "--check", "edit.json", expected=3)
    other = root / "different.py"
    other.write_text(service.read_text().replace("tx.enqueue(key)", "pass"))
    stale = call("cancel", other, "--check", baseline, expected=4)
    assert "implementation" in stale["changed"]
    exported = call("corpus", examples, "--store", "pairs")
    outcomes = inspect_bundle(root / "pairs", exported)
    assert all(digest(p) == version for p, version in original.items())
    incomplete = call("corpus", root, "--store", "incomplete", expected=3)
    assert incomplete["pairs"] == 0 and not (root / "incomplete").exists()
    return dict(local=True, ci_eligible=False, training_only=True, owner_decision="pending",
                source_sha256=original[service], revisions=revisions, cases=cases, delivery="unknown",
                independently_checked_databases=len(seen), automatic_retries=0, audit_edit=altered["status"],
                changed=stale["status"], pairs=outcomes, incomplete=incomplete["status"],
                original_files_unchanged=True)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        print(json.dumps(verify(Path(folder).resolve()), indent=2))
