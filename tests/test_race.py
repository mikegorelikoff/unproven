"""Public CLI and observer fault checks for the local A1 schedule."""
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from contracts import cli, outbox_db, protocol
from contracts.race import STORY_FILE, race

SOURCE = Path(__file__).resolve().parents[1] / "examples/outbox/reserve.py"
CLI = Path(sys.executable).with_name("contracts")


class Race(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.service = self.root / "service.py"
        self.service.write_bytes(SOURCE.read_bytes())

    def call(self, *args, code=0, store="run", report=None):
        target = ["--store", store]
        if report is not None:
            archive = self.root / "report.json"
            archive.write_text(json.dumps(report))
            target = ["--check", archive]
        p = subprocess.run([CLI, "race", self.service, *target, *args], cwd=self.root, timeout=40,
                           capture_output=True)
        self.assertEqual(p.stderr, b"")
        self.assertEqual(p.returncode, code, p.stdout[-700:])
        result = json.loads(p.stdout)
        if code != 2:
            self.assertFalse(result["ci_eligible"])
            self.assertFalse(result["code_checked"])
            self.assertEqual(result["score"], {"matched": int(code == 0), "total": 1})
        return result

    def change(self, old, new):
        original = SOURCE.read_text()
        self.assertIn(old, original)
        self.service.write_text(original.replace(old, new))

    def test_barrier_and_sequential_control(self):
        report = self.call("--delay-ms", "60")
        self.assertEqual(report["static"]["status"], "unknown")
        self.assertEqual(report["static"]["sequential_handler"]["status"], "conditional")
        self.assertEqual(report["delivery"]["status"], "unknown")
        self.assertEqual(len({run["record"]["plan"]["run"] for run in report["runs"]}), 3)
        for i, run in enumerate(report["runs"]):
            result, record = run["result"], run["record"]
            events = record["events"]
            self.assertEqual([e["position"] for e in events], list(range(1, len(events) + 1)))
            if i < 2:
                self.assertEqual([e["phase"] for e in events[:4]], ["read", "read", "release", "locked"])
                self.assertEqual({e["call"] for e in events[:2]}, {c["call"] for c in record["plan"]["calls"]})
                self.assertEqual([e["occupied"] for e in events[:2]], [False, False])
                self.assertEqual(result["overlap"]["status"], "satisfied")
            else:
                self.assertEqual([e["phase"] for e in events], ["read", "locked", "commit", "close"] * 2)
                self.assertEqual(result["overlap"]["status"], "unknown")
                self.assertIn("sequential", result["overlap"]["reason"])
            first, second = result["steps"]
            self.assertEqual(first["reply"], second["reply"])
            self.assertEqual(first["reply"], "reserved")
            self.assertEqual(first["snapshot"], second["snapshot"])
            self.assertEqual(record["final"]["outbox"]["rows"][0]["tx"], first["tx"])
            self.assertEqual(first["checks"]["REQ-1"]["status"], "satisfied")
            self.assertEqual(second["checks"]["INV-1"]["status"], "satisfied")
        self.assertTrue(self.call("--delay-ms", "60", report=report)["audited"])
        self.assertEqual(self.call(code=2)["status"], "invalid")

    def test_same_wrong_result_has_no_credit(self):
        report = self.call("--variant", "stale-read", code=1)
        for run in report["runs"][:2]:
            record, result = run["record"], run["result"]
            self.assertEqual(result["status"], "violated")
            self.assertEqual(result["overlap"]["status"], "satisfied")
            self.assertEqual(result["cause"], "extra-debit")
            self.assertEqual(record["final"]["inventory"]["rows"][0]["stock"], 1)
            self.assertEqual(result["extra_transactions"], [record["final"]["debits"]["rows"][1]["tx"]])
            self.assertEqual([s["reply"] for s in result["steps"]], ["reserved"] * 2)
        self.assertEqual(report["runs"][2]["result"]["status"], "satisfied")
        self.assertTrue(self.call("--variant", "stale-read", report=report, code=1)["audited"])

    def test_missing_tables_retain_other_observations(self):
        for table in ("all", "outbox"):
            run = self.call("--deny-read", table, store=table, code=3)["runs"][0]
            self.assertEqual(run["result"]["overlap"]["status"], "satisfied")
            for step, rule in zip(run["result"]["steps"], ("REQ-1", "INV-1")):
                checks = step["checks"]
                self.assertEqual(checks["reply"]["status"], "satisfied")
                self.assertEqual(checks["debit"]["status"], "satisfied" if table == "outbox" else "unknown")
                self.assertEqual(checks[rule]["status"], "unknown")
                self.assertIn("outbox", checks[rule]["reason"])

    def test_missing_arrival_bad_tx_and_stopped_worker(self):
        execute = protocol.execute
        for mode in ("arrival", "tx", "stop", "release", "position", "version", "capabilities", "reset"):
            def disrupt(*args, **kwargs):
                raw, error = execute(*args, **kwargs)
                caps, reset, *events = [json.loads(line) for line in raw.splitlines()]
                if len(events) == 9:
                    if mode == "arrival":
                        events.pop(0)
                        for pos, event in enumerate(events, 1):
                            event["position"] = pos
                    if mode == "tx":
                        events[1]["tx"] = events[0]["tx"]
                    if mode == "stop":
                        events = events[:5]
                        error = "worker stopped"
                    if mode == "release":
                        events[2]["participants"].reverse()
                    if mode == "position":
                        events[0]["position"] = True
                    if mode == "version":
                        events[0]["version"] = 2
                    if mode == "capabilities":
                        caps["observations"].remove("outbox")
                    if mode == "reset":
                        reset["snapshot"]["inventory"]["rows"].clear()
                return b"\n".join(json.dumps(e).encode() for e in [caps, reset, *events]), error
            with patch.object(protocol, "execute", side_effect=disrupt):
                report = race(cli.arguments(["race", str(self.service), "--store", str(self.root / mode)]))
            self.assertEqual(report["score"], dict(matched=0, total=1))
            result = report["runs"][0]["result"]
            self.assertEqual(result["overlap"]["status"], "unknown")
            self.assertTrue(result["overlap"]["reason"])
            if mode == "stop":
                self.assertEqual(result["steps"][0]["reply"], "reserved")
            self.assertEqual(report["runs"][2]["result"]["status"], "satisfied")

    def test_archive_reconstructs_both_runs_and_control(self):
        original = self.call()
        for case in ("missing", "duplicate", "method", "scope", "wrong-row", "move", "control",
                     "score", "version", "swapped-reply"):
            with self.subTest(case=case):
                data = deepcopy(original)
                runs = data["runs"]
                record = runs[1]["record"]
                if case == "missing":
                    runs.pop(1)
                elif case == "duplicate":
                    runs[1] = runs[0]
                elif case in ("method", "scope"):
                    record["plan"][case] = "other"
                elif case == "wrong-row":
                    record["final"]["outbox"]["rows"][0]["call"] = "other"
                elif case == "move":
                    record["events"][0]["trace"] = runs[0]["record"]["plan"]["trace"]
                elif case == "control":
                    runs[2]["record"]["events"][4]["occupied"] = False
                elif case == "score":
                    data["score"]["matched"] = True
                elif case == "version":
                    record["plan"]["revision"] = "old"
                else:
                    record["events"][4]["reply"] = "rejected"
                self.call(report=data, code=4 if case == "version" else 3)

    def test_implementation_and_rule_are_versioned_separately(self):
        old = self.call()
        self.change("        tx.enqueue(key)", "    tx.enqueue(key)")
        bad = self.call(code=1, store="moved")
        self.assertEqual(bad["changed_rules"], [])
        self.assertEqual(bad["static"]["sequential_handler"]["status"], "counterexample")
        self.assertEqual(bad["runs"][0]["result"]["steps"][1]["checks"]["INV-1"]["status"], "violated")
        self.assertIn("implementation", self.call(report=old, code=4)["changed"])
        self.change("effects.Count == 0 && effects.Unchanged", "effects.Count >= 0")
        weak = self.call(code=3, store="weak")
        self.assertEqual(weak["changed_rules"], ["INV-1"])
        changes = self.call(report=old, code=4)["changed"]
        self.assertIn("rules", changes)
        self.assertNotIn("implementation", changes)
        self.call("--variant", "stale-read", code=1, store="weak-bad")

    def test_static_scope_stays_open(self):
        self.change('return "reserved"', 'if units > 3:\n        return "error"\n    return "reserved"')
        run = self.call()
        self.assertEqual(run["static"]["status"], "unknown")
        self.assertEqual(run["static"]["sequential_handler"]["status"], "unknown")
        self.assertEqual(run["status"], "satisfied")
        self.change("    tx.checkpoint()", "    pass")
        missing = self.call(code=3, store="no-point")
        self.assertEqual(missing["runs"][0]["result"]["steps"][0]["checks"]["staged"]["status"], "unknown")

    def test_failed_barrier_and_bad_arguments(self):
        self.change("    if not tx.exists", '    if tx.request["step"] == 2:\n'
                    '        raise RuntimeError("interrupted")\n    if not tx.exists')
        report = self.call(code=3)
        self.assertEqual(report["runs"][0]["result"]["overlap"]["status"], "unknown")
        self.assertEqual(report["runs"][0]["record"]["final"]["debits"]["rows"], [])
        self.call("--delay-ms", "-1", code=2, store="invalid")
        self.assertFalse((self.root / "invalid").exists())

    def test_contract_version_and_requirement_text_invalidate_archive(self):
        old = self.call()
        self.change("reserve/v1", "reserve/v2")
        self.call(report=old, code=4)
        self.service.write_bytes(SOURCE.read_bytes())
        requirements = self.root / "updated.md"
        requirements.write_bytes(STORY_FILE.read_bytes() + b"\nupdated schedule expectation\n")
        with patch("contracts.race.STORY_FILE", requirements):
            result = race(cli.arguments(["race", str(self.service), "--check", str(self.root / "report.json")]))
        self.assertEqual(result["status"], "stale")
        self.assertIn("requirements", result["changed"])
        self.assertEqual(result["score"], dict(matched=0, total=1))

    def test_lost_close_keeps_observed_extra_transaction(self):
        execute = protocol.execute

        def missing(*args, **kwargs):
            raw, error = execute(*args, **kwargs)
            lines = raw.splitlines()
            self.assertEqual(json.loads(lines[-1])["phase"], "close")
            return b"\n".join(lines[:-1]), error

        with patch.object(protocol, "execute", missing):
            args = cli.arguments(["race", str(self.service), "--store", str(self.root / "db"),
                                  "--variant", "stale-read"])
            result = race(args)
        first = result["runs"][0]["result"]
        self.assertEqual(first["overlap"]["status"], "unknown")
        self.assertEqual(first["extra_transactions"], [first["steps"][1]["tx"]])
        self.assertEqual(result["score"]["matched"], 0)

    def test_first_commit_identifies_winner_even_if_row_ids_change(self):
        self.change("        tx.enqueue(key)", '        tx.enqueue(key)\n'
                    '        tx.db.execute("UPDATE debits SET id=3 WHERE id=1 AND '
                    '(SELECT COUNT(*) FROM debits)=2")')
        run = self.call("--variant", "stale-read", code=1)["runs"][0]
        self.assertEqual(run["record"]["final"]["debits"]["rows"][0]["id"], 2)
        self.assertEqual(run["result"]["extra_transactions"], [run["result"]["steps"][1]["tx"]])

    def test_final_outbox_loss_keeps_overlap_and_debit(self):
        read = outbox_db.read

        def final_missing(db, *args):
            return read(db, "outbox" if args else None)

        with patch.object(outbox_db, "read", final_missing):
            result = race(cli.arguments(["race", str(self.service), "--store", str(self.root / "db")]))
        self.assertEqual(result["score"]["matched"], 0)
        first = result["runs"][0]["result"]
        self.assertEqual(first["status"], "unknown")
        self.assertEqual(first["overlap"]["status"], "satisfied")
        checks = first["steps"][1]["checks"]
        self.assertEqual(checks["debit"]["status"], "satisfied")
        self.assertEqual(checks["INV-1"]["status"], "unknown")
        self.assertIn("outbox", checks["INV-1"]["reason"])

    def test_write_and_restore_before_barrier_is_not_allowed(self):
        self.change("    if not tx.exists", '    tx.db.execute("PRAGMA query_only=OFF")\n'
                    '    tx.db.execute("UPDATE inventory SET stock=stock-1")\n'
                    '    tx.db.execute("UPDATE inventory SET stock=stock+1")\n    if not tx.exists')
        for run in self.call(code=3)["runs"]:
            self.assertEqual(run["result"]["overlap"]["status"], "unknown")
            self.assertEqual(run["record"]["initial"], run["record"]["final"])
            self.assertNotIn("release", [event["phase"] for event in run["record"]["events"]])
