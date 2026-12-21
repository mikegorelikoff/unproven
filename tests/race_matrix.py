"""Independent check of the installed command against disposable, on-disk databases."""
from contextlib import closing
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from unittest.mock import patch

from contracts import cli, protocol

SERVICE = Path(__file__).resolve().parents[1] / "examples/outbox/reserve.py"
CLI = Path(sys.executable).with_name("contracts")
SCHEDULES = ["overlap", "overlap", "sequential"]


def read_database(file):
    with closing(sqlite3.connect(file.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        db.row_factory = sqlite3.Row
        return {name: [dict(row) for row in db.execute(f"SELECT * FROM {name} ORDER BY 1")]
                for name in ("inventory", "debits", "outbox")}


def check_initial_states(service, store):
    execute = protocol.execute
    seen = []

    def observe(adapter, *args, **kwargs):
        db = Path(adapter.command[-1])
        before = read_database(db)
        assert before == dict(inventory=[dict(stock=3, run=args[0])], debits=[], outbox=[])
        seen.append(args[0])
        return execute(adapter, *args, **kwargs)

    with patch.object(protocol, "execute", observe):
        result = cli.dispatch(cli.arguments(["race", str(service), "--store", str(store)]))
    assert result["status"] == "satisfied" and len(set(seen)) == 3
    return len(seen)


def verify_run(run, database, schedule, double, hidden, identifiers):
    data, result = run["record"], run["result"]
    plan = data["plan"]
    calls = plan["calls"]
    assert plan["schedule"] == schedule and len(calls) == 2
    for uid in [plan["run"], plan["trace"], *(c[k] for c in calls for k in ("tx", "call"))]:
        assert uid not in identifiers
        identifiers.add(uid)
    events = data["events"]
    capabilities, reset = data["headers"]
    assert capabilities["type"] == "capabilities" and capabilities["version"] == 1
    assert capabilities["observations"] == ["schedule", "reply", "staged", "inventory", "debits", "outbox"]
    assert reset["type"] == "reset" and reset["snapshot"] == data["initial"]
    for i, event in enumerate(events, 1):
        assert event["version"] == 1 and event["position"] == i
        assert all(event[k] == plan[k] for k in ("run", "trace"))
        if event["phase"] != "release":
            assert all(event[k] == v for k, v in calls[event["step"] - 1].items())
    phases = [e["phase"] for e in events]
    if schedule == "overlap":
        assert phases[:3] == ["read", "read", "release"]
        assert {e["step"] for e in events[:2]} == {1, 2}
        assert not any(e["occupied"] for e in events[:2])
        assert events[2]["participants"] == calls and result["overlap"]["status"] == "satisfied"
    else:
        assert phases == ["read", "locked", "commit", "close"] * 2
        assert result["overlap"]["status"] == "unknown"
    protected = [e for e in events if e["phase"] in ("locked", "commit")]
    assert [e["phase"] for e in protected] == ["locked", "commit"] * 2
    assert [e["occupied"] for e in protected[::2]] == [False, True]
    commits = protected[1::2]
    assert [e["reply"] for e in commits] == ["reserved", "reserved"]
    assert {e["tx"] for e in commits} == {c["tx"] for c in calls}
    rows = read_database(database)
    for name in rows:
        if hidden and name == "outbox":
            assert "reason" in data["final"][name]
        else:
            assert rows[name] == data["final"][name]["rows"]
    assert rows["inventory"] == [dict(run=plan["run"], stock=1 if double else 2)]
    expected = commits if double else commits[:1]
    assert rows["debits"] == [dict(run=plan["run"], call=c["call"], tx=c["tx"], id=i, key="A", units=1)
                              for i, c in enumerate(expected, 1)]
    if double:
        assert result["extra_transactions"] == [commits[1]["tx"]] and result["status"] == "violated"
    else:
        first = commits[0]
        assert rows["outbox"] == [dict(id=1, key="A", run=plan["run"], call=first["call"],
                                       tx=first["tx"], debit_tx=first["tx"])]
        assert result["status"] == ("unknown" if hidden else "satisfied")
    return dict(schedule=schedule, phases=phases, commit_order=[c["step"] for c in commits],
                replies=[c["reply"] for c in commits], overlap=result["overlap"]["status"],
                stock=rows["inventory"][0]["stock"], debits=len(rows["debits"]),
                outbox=len(rows["outbox"]), status=result["status"])


def matrix(root):
    source = root / "service.py"
    original = SERVICE.read_bytes()
    source.write_bytes(original)

    def invoke(*args, code=0, program=source):
        proc = subprocess.run([CLI, "race", program, *args], cwd=root,
                              capture_output=True, timeout=40)
        assert proc.returncode == code and not proc.stderr, (proc.stderr, proc.stdout[-500:])
        report = json.loads(proc.stdout)
        assert report["score"] == dict(matched=int(code == 0), total=1)
        assert report["local"] and not report["ci_eligible"] and not report["code_checked"]
        return report

    identifiers, cases = set(), {}
    for case, flags, code in (("normal", [], 0), ("delayed", ["--delay-ms", "80"], 0),
                              ("double", ["--variant", "stale-read"], 1),
                              ("hidden", ["--deny-read", "outbox"], 3)):
        report = invoke("--store", case, *flags, code=code)
        assert report["delivery"]["status"] == report["static"]["status"] == "unknown"
        assert report["owner_decision"]["status"] == "pending"
        assert len(report["runs"]) == 3
        runs = [verify_run(run, root / case / f"{i}-{schedule}.sqlite3", schedule,
                           case == "double" and i < 3, case == "hidden", identifiers)
                for i, (run, schedule) in enumerate(zip(report["runs"], SCHEDULES), 1)]
        saved = root / (case + ".json")
        saved.write_bytes(json.dumps(report).encode())
        audit = invoke("--check", saved, *flags, code=code)
        assert audit["audited"] and audit["runs"] == report["runs"]
        cases[case] = dict(score=report["score"], status=report["status"], runs=runs)
    baseline = json.loads((root / "normal.json").read_bytes())
    copied = deepcopy(baseline)
    copied["runs"][1] = copied["runs"][0]
    (root / "duplicate.json").write_text(json.dumps(copied))
    rejected = invoke("--check", "duplicate.json", code=3)
    changed = root / "changed.py"
    changed.write_bytes(original.replace(b"        tx.enqueue", b"    tx.enqueue"))
    stale = invoke("--check", "normal.json", program=changed, code=4)
    assert "implementation" in stale["changed"]
    fixture = f'    with open({str(changed)!r}, "ab") as f:\n        f.write(b"\\n")\n'
    changed.write_bytes(original.replace(b"    if not", fixture.encode() + b"    if not"))
    drift = invoke("--store", "drift", program=changed, code=4)
    assert "source" in drift["changed"]
    initial = check_initial_states(source, root / "reset")
    assert original == SERVICE.read_bytes() == source.read_bytes()
    return dict(method=baseline["method"], revision=baseline["revision"], source_sha256=sha256(original).hexdigest(),
                local=True, ci_eligible=False, owner_decision="pending", code_checked=False, delivery="unknown",
                independently_checked_initial_states=initial, independently_checked_final_states=len(cases) * 3,
                original_files_unchanged=True, duplicate_run=rejected["score"], changed=stale["status"],
                drift=drift["status"], cases=cases)


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("run without -O to enable checks")
    with tempfile.TemporaryDirectory() as work:
        print(json.dumps(matrix(Path(work).resolve()), indent=2))
