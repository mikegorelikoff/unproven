"""The outbox trace has independent reply, checkpoint and persistence observations."""
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from contracts import outbox, protocol
from contracts.cli import arguments
from contracts.outbox_checks import localization, persistence

SERVICE = Path(__file__).resolve().parents[1] / "examples/outbox/reserve.py"
CLI = Path(sys.executable).with_name("contracts")


class Outbox(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.service = self.root / "sample.py"
        self.service.write_bytes(SERVICE.read_bytes())
        self.prior = self.root / "previous.json"

    def command(self, *args, store="db"):
        return ["outbox", str(self.service), "--store", str(self.root / store), *map(str, args)]

    def call(self, *args, code=0, store="db"):
        proc = subprocess.run([CLI, *self.command(*args, store=store)], cwd=self.root,
                              capture_output=True, timeout=20)
        self.assertEqual(proc.stderr, b"")
        self.assertEqual(proc.returncode, code, proc.stdout[-800:])
        report = json.loads(proc.stdout)
        if code != 2:
            self.assertFalse(report["ci_eligible"])
            self.assertEqual(report["delivery"]["status"], "unknown")
        return report

    def mutate(self, old, new):
        text = self.service.read_text()
        self.assertIn(old, text)
        self.service.write_text(text.replace(old, new))

    def test_control_and_no_store_reuse(self):
        report = self.call()
        self.assertEqual(report["static"]["status"], "conditional")
        self.assertEqual([p["writes"] for p in report["static"]["paths"]], [["debit", "enqueue"], []])
        self.assertTrue(report["static"]["operations"])
        a, b = report["steps"]
        self.assertEqual(a["snapshot"], b["snapshot"])
        self.assertNotEqual(a["tx"], b["tx"])
        self.assertEqual(a["snapshot"]["outbox"]["rows"][0]["tx"], a["tx"])
        self.assertEqual(self.call(code=2)["status"], "invalid")
        self.prior.write_text(json.dumps(report))
        repeat = self.call("--previous", self.prior, store="second")
        self.assertEqual(repeat["previous"]["status"], "unchanged")
        self.assertNotEqual(report["run"], repeat["run"])
        debit, event = persistence(repeat["steps"][0]["snapshot"], a["snapshot"], *repeat["steps"])
        self.assertEqual((debit["status"], event["status"]), ("violated", "violated"))

    def test_only_exact_localization_counts(self):
        report = self.call("--variant", "duplicate-event", code=1)
        self.assertEqual(report["localization"], dict(planned=1, located=1))
        a, b = report["steps"]
        event = b["checks"]["INV-1"]
        self.assertEqual(event["cause"], "duplicate-event")
        self.assertEqual(event["extra_rows"], b["snapshot"]["outbox"]["rows"][1:])
        self.assertEqual(event["extra_rows"][0]["tx"], b["tx"])
        self.assertEqual(event["extra_rows"][0]["debit_tx"], a["tx"])
        for field, value in (("id", "reserve/v1/debit"), ("cause", "wrong"), ("extra_rows", [])):
            bad = deepcopy(report["steps"])
            bad[1]["checks"]["INV-1"][field] = value
            self.assertEqual(localization(bad, "duplicate-event", True)["located"], 0)
        b["prefix"].pop()
        self.assertEqual(localization([a, b], "duplicate-event", True)["located"], 0)

    def test_read_denied(self):
        for table in ("all", "outbox"):
            report = self.call("--variant", "duplicate-event", "--deny-read", table, store=table, code=3)
            self.assertEqual(report["localization"], dict(planned=1, located=0))
            for step in report["steps"]:
                checks = step["checks"]
                self.assertEqual(checks["reply"]["status"], "satisfied")
                self.assertEqual(checks["staged"]["status"], "satisfied")
                self.assertEqual(checks["debit"]["status"], "unknown" if table == "all" else "satisfied")
                event = checks["REQ-1" if step["step"] == 1 else "INV-1"]
                self.assertEqual(event["status"], "unknown")
                self.assertIn("outbox", event["reason"])

    def test_rollback_has_no_durable_writes(self):
        report = self.call("--variant", "rollback", code=1)
        for step in report["steps"]:
            self.assertEqual(step["barrier"], "rolled-back")
            self.assertEqual(step["snapshot"], report["initial"])
            self.assertEqual(step["checks"]["staged"]["status"], "satisfied")
            self.assertEqual(step["checks"]["debit"]["status"], "violated")
            self.assertEqual(step["checks"]["REQ-1"]["status"], "violated")

    def test_wrong_second_reply_keeps_persistence(self):
        self.mutate('return "reserved"', 'return "reserved" if tx.request["step"] == 1 else "error"')
        a, b = self.call(code=1)["steps"]
        self.assertEqual(a["snapshot"], b["snapshot"])
        self.assertEqual(a["checks"]["reply"]["status"], "satisfied")
        self.assertEqual(b["checks"]["reply"]["status"], "violated")
        for rule in ("debit", "INV-1"):
            self.assertEqual(b["checks"][rule]["status"], "satisfied")

    def test_same_count_row_swap(self):
        self.mutate("    # @assert", '    else:\n        tx.db.execute("DELETE FROM outbox")\n'
                    '        tx.enqueue(key)\n    # @assert')
        report = self.call(code=1)
        a, b = report["steps"]
        self.assertEqual(b["checks"]["staged"]["status"], "satisfied")
        self.assertEqual(b["checks"]["INV-1"]["cause"], "unexpected-outbox-state")
        self.assertEqual(b["snapshot"]["outbox"]["rows"][0]["id"], 2)
        self.assertEqual(a["snapshot"]["debits"], b["snapshot"]["debits"])

    def test_same_rules_body_mutation(self):
        # A single indentation change takes the enqueue out of the first-call branch.
        self.mutate("        tx.enqueue(key)", "    tx.enqueue(key)")
        repeat = self.call(store="repeat", code=1)
        self.assertEqual(repeat["changed_rules"], [])
        self.assertEqual(repeat["static"]["status"], "counterexample")
        self.assertEqual(repeat["static"]["prefix"], ["A1", "A1"])
        first, second = repeat["steps"]
        self.assertEqual(first["checks"]["REQ-1"]["status"], "satisfied")
        self.assertEqual(second["checks"]["INV-1"]["cause"], "duplicate-event")
        self.assertEqual(second["checks"]["reply"]["status"], "satisfied")
        self.assertEqual(second["checks"]["debit"]["status"], "satisfied")
        self.assertEqual(repeat["localization"], dict(planned=0, located=0))
        self.service.write_bytes(SERVICE.read_bytes())
        self.mutate("        tx.enqueue(key)", "        tx.enqueue(key)\n    tx.enqueue(key)")
        report = self.call(code=1)
        self.assertEqual(report["changed_rules"], [])
        self.assertEqual(report["static"]["status"], "counterexample")
        self.assertEqual(report["static"]["prefix"], ["A1"])
        self.assertEqual(report["steps"][0]["checks"]["REQ-1"]["status"], "violated")
        self.assertEqual(report["localization"], dict(planned=0, located=0))

    def test_weakened_rule_cannot_hide_event(self):
        self.prior.write_text(json.dumps(self.call()))
        self.mutate("effects.Count == 0 && effects.Unchanged", "effects.Count >= 0")
        review = self.call("--previous", self.prior, store="weaker", code=4)
        self.assertEqual(review["changed_rules"], ["INV-1"])
        self.assertEqual(review["current_status"], "unknown")
        changes = review["previous"]["changed"]
        self.assertIn("rules", changes)
        self.assertNotIn("implementation", changes)
        bad = self.call("--variant", "duplicate-event", store="bad", code=1)
        self.assertEqual(bad["steps"][1]["checks"]["INV-1"]["cause"], "duplicate-event")
        self.assertEqual(bad["localization"], dict(planned=1, located=0))

    def test_previous_point_encoding_does_not_change_source_rules(self):
        from contracts.evidence import fingerprint
        prior = self.call()
        inputs = prior["inputs"]
        inputs["rules"]["staged"]["point"] = [33, 4]
        inputs["verifier"] = "legacy"
        prior["revision"] = fingerprint(inputs)
        self.prior.write_text(json.dumps(prior))
        previous = self.call("--previous", self.prior, store="upgrade", code=4)["previous"]
        self.assertEqual(previous, dict(status="stale", changed=["verifier"], reused=False))

    def test_unsupported_path_is_separate(self):
        self.mutate('return "reserved"', 'if units > 3:\n        return "other"\n    return "reserved"')
        report = self.call()
        self.assertEqual(report["status"], "satisfied")
        self.assertEqual(report["static"]["status"], "unknown")
        self.assertTrue(report["static"]["reason"])
        self.assertFalse(report["code_checked"])

    def test_unreached_checkpoint(self):
        self.mutate("    tx.checkpoint()", "    if False:\n        tx.checkpoint()")
        report = self.call(code=3)
        self.assertEqual(report["steps"][0]["checks"]["staged"]["status"], "unknown")
        self.assertEqual(report["steps"][0]["checks"]["debit"]["status"], "satisfied")

    def test_missing_barrier_and_packet_identity(self):
        execute = protocol.execute
        for key in ("close", "run", "step", "tx", "call", "key", "trace"):
            def damaged(*args, **kwargs):
                raw, error = execute(*args, **kwargs)
                lines = raw.splitlines()
                if key == "close":
                    lines.pop()
                else:
                    lines[1] = json.dumps(dict(json.loads(lines[1]), **{key: True})).encode()
                return b"\n".join(lines), error
            with patch.object(protocol, "execute", side_effect=damaged) as process:
                result = outbox.outbox(arguments(self.command(store=key)))
            self.assertEqual(process.call_count, 1)
            self.assertEqual(result["status"], "unknown")
            for step in result["steps"]:
                self.assertEqual(step["checks"]["debit"]["status"], "unknown")
                self.assertIsNone(step["snapshot"])
            if key == "close":
                self.assertEqual(result["steps"][0]["checks"]["reply"]["status"], "satisfied")

    def test_unconfirmed_reset_and_invalid_previous(self):
        with patch.object(outbox.outbox_db, "read", return_value={}), patch.object(protocol, "execute") as proc:
            result = outbox.outbox(arguments(self.command()))
            proc.assert_not_called()
        self.assertEqual(result["status"], "unknown")
        self.prior.write_text('{"method": "sqlite-outbox", "inputs": {}}')
        self.call("--previous", self.prior, store="unsafe", code=2)
        self.assertFalse((self.root / "unsafe").exists())

    def test_driver_owns_transaction_boundary(self):
        for variant in ("control", "rollback"):
            self.service.write_bytes(SERVICE.read_bytes())
            anchor = "        tx.enqueue(key)" if variant == "control" else "    # @assert"
            self.mutate(anchor, '        tx.db.commit()\n        tx.db.execute("BEGIN IMMEDIATE")\n' + anchor)
            first, second = self.call("--variant", variant, code=3, store=variant)["steps"]
            self.assertEqual(first["barrier"], "unknown")
            self.assertIn("not authorized", first["reason"])
            self.assertIsNone(second["snapshot"])

    def test_repeat_must_preserve_actual_snapshot(self):
        self.mutate("    # @assert", '    tx.db.execute("UPDATE inventory SET stock=?", '
                    '(tx.request["step"],))\n    # @assert')
        first, second = self.call(code=1)["steps"]
        self.assertEqual(first["snapshot"]["inventory"]["rows"][0]["stock"], 1)
        self.assertEqual(second["snapshot"]["inventory"]["rows"][0]["stock"], 2)
        self.assertEqual(second["checks"]["debit"]["status"], "violated")

    def test_missing_first_read_cannot_establish_unchanged_rows(self):
        read = outbox.outbox_db.read
        count = 0

        def missing_once(path, deny=None):
            nonlocal count
            count += 1
            return read(path, "outbox" if count == 2 else None)
        with patch.object(outbox.outbox_db, "read", side_effect=missing_once):
            result = outbox.outbox(arguments(self.command()))
        first, second = result["steps"]
        self.assertEqual(first["checks"]["REQ-1"]["status"], "unknown")
        self.assertEqual(second["checks"]["INV-1"]["status"], "unknown")
        self.assertEqual(second["checks"]["debit"]["status"], "satisfied")
        self.assertIn("rows", second["snapshot"]["outbox"])

    def test_unreproducible_duplicate_never_scores(self):
        log = self.root / "calls"
        self.mutate("    # @assert", f"    from pathlib import Path\n    log = Path({str(log)!r})\n"
                    '    with log.open("a") as f:\n        print(tx.request["run"], file=f)\n'
                    '    if len(log.read_text().splitlines()) > 2:\n        tx.enqueue(key)\n    # @assert')
        report = self.call("--variant", "duplicate-event", code=1)
        runs = log.read_text().splitlines()
        self.assertEqual(len(runs), 4)
        self.assertEqual(runs[:2], [report["run"]] * 2)
        self.assertNotEqual(runs[2], runs[0])
        self.assertEqual(report["steps"][1]["checks"]["INV-1"]["cause"], "duplicate-event")
        self.assertEqual(report["localization"], dict(planned=1, located=0))
