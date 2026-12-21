"""Independent installed-CLI check. Emit a path-free summary only after reading every database."""
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from unittest.mock import patch

import contracts
from contracts import cli, protocol

SERVICE = Path(__file__).resolve().parents[1] / "examples/outbox/reserve.py"
CLI = Path(sys.executable).with_name("contracts")


def check_intermediate_snapshots(root, source, variant):
    """Observe the real database before the first worker and after each worker exits."""
    store = root / ("audit-" + variant)
    database = store / "outbox.sqlite3"
    snapshots = []
    execute = protocol.execute

    def capture():
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            snapshots.append({table: dict(rows=[dict(r) for r in db.execute(f"SELECT * FROM {table} ORDER BY 1")])
                              for table in ("inventory", "debits", "outbox")})

    def recording(adapter, *args, **kwargs):
        primary = Path(adapter.command[-1]) == database
        if primary and not snapshots:
            capture()
        result = execute(adapter, *args, **kwargs)
        if primary:
            capture()
        return result

    args = cli.arguments(["outbox", str(source), "--store", str(store), "--variant", variant])
    with patch.object(protocol, "execute", recording):
        result = cli.dispatch(args)
    assert snapshots == [result["initial"], *(step["snapshot"] for step in result["steps"])]
    stocks = [s["inventory"]["rows"][0]["stock"] for s in snapshots]
    assert stocks == [3, 2, 2]
    assert [len(s["debits"]["rows"]) for s in snapshots] == [0, 1, 1]
    events = [len(s["outbox"]["rows"]) for s in snapshots]
    assert events == [0, 1, 2 if variant == "duplicate-event" else 1]
    return stocks, events


def verify_database(store, report, rows):
    first, second = report["steps"]
    run = report["run"]
    assert report["initial"] == dict(inventory=dict(rows=[dict(run=run, stock=3)]),
                                     debits=dict(rows=[]), outbox=dict(rows=[]))
    assert first["call"] != second["call"] and first["tx"] != second["tx"]
    assert all(step["run"] == run and step["trace"] == report["trace"] and
               step["reply"] == "reserved" and step["key"] == "A" and step["units"] == 1
               for step in (first, second))
    with closing(sqlite3.connect((store / "outbox.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("SELECT * FROM inventory").fetchall() == [(run, 2 if rows else 3)]
        assert db.execute("SELECT * FROM debits").fetchall() == (
            [(1, run, "A", 1, first["tx"], first["call"])] if rows else [])
        events = db.execute("SELECT * FROM outbox ORDER BY id").fetchall()
        assert events == [(i, run, "A", s["tx"], s["call"], first["tx"])
                          for i, s in enumerate(report["steps"][:rows], 1)]
        for table, observed in second["snapshot"].items():
            if "rows" in observed:
                db.row_factory = sqlite3.Row
                assert [dict(r) for r in db.execute(f"SELECT * FROM {table} ORDER BY 1")] == observed["rows"]


def matrix(root):
    original = SERVICE.read_bytes()
    source = root / "service.py"
    source.write_bytes(original)
    runs, traces = set(), set()
    cases = {}

    def invoke(name, code, rows, *arguments, copied=False, fixture=source):
        store = root / name
        command = [sys.executable, "-B", "-m", "contracts"] if copied else [CLI]
        proc = subprocess.run([*command, "outbox", fixture, "--store", store, *arguments],
                              capture_output=True, timeout=20, cwd=root)
        assert not proc.stderr and proc.returncode == code, (name, proc.stderr, proc.stdout[-600:])
        data = json.loads(proc.stdout)
        assert data["status"] == {0: "satisfied", 1: "violated", 3: "unknown", 4: "stale"}[code]
        assert data["local"] and not data["ci_eligible"] and not data["code_checked"]
        assert data["owner_decision"]["status"] == "pending" and data["delivery"]["status"] == "unknown"
        assert data["run"] not in runs and data["trace"] not in traces
        traces.add(data["trace"])
        runs.add(data["run"])
        verify_database(store, data, rows)
        cases[name] = dict(status=data["status"], committed_rows=rows,
                           localization=data["localization"],
                           obligations={k: v["status"] for k, v in data["steps"][1]["checks"].items()})
        return data

    control = invoke("control", 0, 1)
    first, second = control["steps"]
    assert control["static"]["status"] == "conditional" and first["snapshot"] == second["snapshot"]
    assert all(step["barrier"] == "committed" for step in (first, second))
    stocks, control_events = check_intermediate_snapshots(root, source, "control")
    _, duplicate_events = check_intermediate_snapshots(root, source, "duplicate-event")
    prior = root / "previous.json"
    prior.write_text(json.dumps(control))
    repeat = invoke("repeat", 0, 1, "--previous", prior)
    assert repeat["previous"] == dict(status="unchanged", changed=[], reused=False)
    duplicate = invoke("duplicate", 1, 2, "--variant", "duplicate-event")
    a, b = duplicate["steps"]
    event = b["checks"]["INV-1"]
    assert len(a["snapshot"]["outbox"]["rows"]) == 1 and len(b["snapshot"]["outbox"]["rows"]) == 2
    assert b["prefix"] == ["A1", "A1"] and event["cause"] == "duplicate-event"
    assert event["id"] == "reserve/v1/INV-1" and event["extra_rows"] == b["snapshot"]["outbox"]["rows"][1:]
    assert duplicate["localization"] == dict(located=1, planned=1)
    rollback = invoke("rollback", 1, 0, "--variant", "rollback")
    for step in rollback["steps"]:
        assert step["snapshot"] == rollback["initial"] and step["barrier"] == "rolled-back"
        assert step["checks"]["staged"]["status"] == "satisfied"
    for table in ("all", "outbox"):
        blocked = invoke("deny-" + table, 3, 2, "--variant", "duplicate-event", "--deny-read", table)
        assert blocked["localization"] == dict(located=0, planned=1)
        for step in blocked["steps"]:
            assert step["checks"]["REQ-1" if step["step"] == 1 else "INV-1"]["status"] == "unknown"
            assert step["checks"]["debit"]["status"] == ("unknown" if table == "all" else "satisfied")
    changed = root / "changed.py"
    changed.write_bytes(original.replace(b'return "reserved"', b'return "reserved" if units else "error"'))
    revision = invoke("new-build", 4, 1, "--previous", prior, fixture=changed)
    assert "implementation" in revision["previous"]["changed"] and revision["current_status"] == "satisfied"
    assert revision["static"]["status"] == "unknown"
    package = shutil.copytree(Path(contracts.__file__).parent, root / "contracts",
                              ignore=shutil.ignore_patterns("__pycache__"))
    observer = package / "outbox_db.py"
    observer.write_bytes(observer.read_bytes() + b"\n# test observer version\n")
    updated = invoke("new-observer", 4, 1, "--previous", prior, copied=True)
    assert "observer" in updated["previous"]["changed"] and updated["current_status"] == "satisfied"
    for key, path in (("source", changed), ("observer", observer)):
        # Only the disposable fixture is deliberately changed during the service call.
        injected = f"    with open({str(path)!r}, 'ab') as stream:\n        stream.write(b'\\n')\n"
        changed.write_bytes(original.replace(b"    if not", injected.encode() + b"    if not"))
        drift = invoke("drift-" + key, 4, 2, "--variant", "duplicate-event", copied=True, fixture=changed)
        assert key in drift["drift"] and drift["current_status"] == "stale"
        assert drift["localization"] == dict(planned=1, located=0)
    assert original == source.read_bytes() == SERVICE.read_bytes()
    assert json.loads(prior.read_bytes()) == control
    assert control["inputs"]["source"] == sha256(original).hexdigest()
    return dict(method=control["method"], local=True, ci_eligible=False, owner_decision="pending",
                delivery="unknown", source="examples/outbox/reserve.py", original_files_unchanged=True,
                control_revision=control["revision"], inputs=control["inputs"], distinct_runs=len(runs),
                independent_sqlite_checks=len(cases), control_stock=stocks,
                control_events=control_events, duplicate_events=duplicate_events,
                replies=[s["reply"] for s in control["steps"]],
                duplicate=dict(id=event["id"], cause=event["cause"], prefix=b["prefix"],
                               extra_row=event["extra_rows"][0]["id"], call=2, linked_to_debit_from=1),
                cases=cases)


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("run without -O to enable checks")
    with tempfile.TemporaryDirectory() as directory:
        print(json.dumps(matrix(Path(directory).resolve()), indent=2))
