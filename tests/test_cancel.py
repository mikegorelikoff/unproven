"""Exercise the cancellation boundary, input revisions and blind fixture generation."""
from copy import deepcopy
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from contracts import cli, protocol
from contracts.cancel import STORY_FILE
from contracts.cancel_checks import outcome
from contracts.corpus import FIXTURES
from contracts.evidence import fingerprint

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
SOURCE = EXAMPLES / "outbox/reserve.py"


class Cancellation(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.service = self.root / "handler.py"
        self.service.write_bytes(SOURCE.read_bytes())

    def call(self, *args, report=None, name="run"):
        target = ["--store", str(self.root / name)]
        if report is not None:
            archive = self.root / "report.json"
            archive.write_text(json.dumps(report))
            target = ["--check", str(archive)]
        result = cli.dispatch(cli.arguments(["cancel", str(self.service), *target, *args]))
        self.assertFalse(result["ci_eligible"])
        self.assertFalse(result["code_checked"])
        self.assertEqual(result["delivery"]["status"], "unknown")
        self.assertEqual(result["owner_decision"]["status"], "pending")
        self.assertEqual(result["rule"]["status"], "training-only")
        return dict(result, command="cancel", local=True)

    def test_confirmed_phases_and_staged_writes(self):
        report = self.call()
        self.assertEqual(report["status"], "satisfied")
        self.assertEqual(report["static"]["status"], "unknown")
        self.assertEqual(report["static"]["sequential_handler"]["status"], "conditional")
        before, after = report["runs"]
        self.assertEqual([x["result"]["phase"] for x in (before, after)], ["before", "after"])
        self.assertEqual([x["result"]["boundary"] for x in (before, after)], ["rollback", "commit"])
        for run in (before, after):
            staged = run["record"]["events"][1]
            self.assertEqual(staged["writes"]["outbox"][0]["debit_tx"], run["record"]["plan"]["tx"])
            self.assertEqual(staged["writes"]["inventory"][0]["stock"], 2)
            self.assertTrue(all(c["status"] == "satisfied" for c in run["result"]["checks"].values()))
        self.assertTrue(self.call(report=report)["audited"])
        with self.assertRaises(FileExistsError):
            self.call()

    def test_ignored_early_cancel(self):
        report = self.call("--variant", "ignore-before")
        self.assertEqual(report["status"], "violated")
        early, late = [r["result"] for r in report["runs"]]
        self.assertEqual((early["phase"], early["boundary"]), ("before", "commit"))
        for k in ("boundary", "debit", "outbox"):
            self.assertEqual(early["checks"][k]["status"], "violated")
        self.assertEqual(late["status"], "satisfied")

    def test_lost_ack_never_retries_or_infers_rollback_from_rows(self):
        args = ("--variant", "lost-ack")
        with patch.object(protocol, "execute", wraps=protocol.execute) as execute:
            report = self.call(*args)
            self.assertTrue(self.call(*args, report=report)["audited"])
            self.assertEqual(execute.call_count, 1)
        self.assertEqual(report["status"], "unknown")
        self.assertEqual((report["attempts"], report["automatic_retries"]), (1, 0))
        run, = report["runs"]
        self.assertEqual(run["record"]["error"].strip(), "adapter exit 75:")
        self.assertEqual(run["record"]["final"]["inventory"]["rows"][0]["stock"], 2)
        for snapshot in ("final", "initial"):
            data = dict(run["record"], final=run["record"][snapshot])
            check = outcome(data, None, [])
            self.assertEqual(check["phase"], "unknown")
            self.assertEqual(check["boundary"], "unknown")
            self.assertIn("acknowledgment", check["reason"])

    def test_loss_of_final_observation_is_per_obligation(self):
        for deny in ("outbox", "all"):
            report = self.call("--deny-read", deny, name=deny)
            self.assertEqual(report["status"], "unknown")
            for run in report["runs"]:
                checks = run["result"]["checks"]
                self.assertEqual(checks["debit"]["status"], "unknown" if deny == "all" else "satisfied")
                self.assertEqual(checks["outbox"]["status"], "unknown")
                self.assertIn("outbox", checks["outbox"]["reason"])
                self.assertEqual(checks["staged"]["status"], "satisfied")
                self.assertNotIn("rows", run["record"]["final"]["outbox"])

    def test_corrupted_journal_and_incomplete_close(self):
        original = self.call()["runs"][1]["record"]
        point = original["events"][1]["visits"][0]["line"]
        for edit in (lambda r: r["events"].pop(), lambda r: r["events"].pop(3),
                     lambda r: r["events"][2].update(version=True),
                     lambda r: r["events"][1].update(tx="wrong"),
                     lambda r: r["events"].insert(2, r["events"][-2]),
                     lambda r: r["headers"][0].update(version=2),
                     lambda r: r["initial"]["inventory"]["rows"][0].update(stock=2),
                     lambda r: r["final"]["debits"]["rows"][0].update(units=True)):
            record = deepcopy(original)
            edit(record)
            result = outcome(record, point, [])
            self.assertEqual(result["status"], "unknown")
            self.assertTrue(result["reason"])
        original["final"]["outbox"]["rows"][0]["debit_tx"] = "different"
        self.assertEqual(outcome(original, point, [])["checks"]["outbox"]["status"], "violated")

    def test_audit_recomputes_and_rejects_mixed_inputs(self):
        original = self.call()
        for edit in (lambda r: r.update(attempts=True), lambda r: r.update(ci_eligible=True),
                     lambda r: r["runs"][1]["record"]["events"].pop(),
                     lambda r: r["runs"][0]["result"].update(phase="after"),
                     lambda r: r["runs"][1]["record"]["plan"].update(tx=r["runs"][0]["record"]["plan"]["tx"]),
                     lambda r: r["runs"].reverse()):
            changed = deepcopy(original)
            edit(changed)
            self.assertEqual(self.call(report=changed)["status"], "unknown")
        changed = deepcopy(original)
        changed["runs"][0]["record"]["plan"]["revision"] = "mixed"
        self.assertEqual(self.call(report=changed)["status"], "stale")
        other = self.root / "other.md"
        other.write_bytes(STORY_FILE.read_bytes() + b"\n")
        with patch("contracts.cancel.STORY_FILE", other):
            self.assertEqual(self.call(report=original)["changed"], ["requirements"])
        self.service.write_text(SOURCE.read_text().replace("reserve/v1", "reserve/v2"))
        self.assertEqual(self.call(report=original)["status"], "stale")

    def test_body_rule_unsupported_path_and_missing_point(self):
        original = self.call()
        self.service.write_text(SOURCE.read_text().replace("        tx.enqueue(key)\n", ""))
        bad = self.call(name="body")
        self.assertEqual(bad["changed_rules"], [])
        self.assertEqual(bad["status"], "violated")
        self.assertEqual(bad["static"]["sequential_handler"]["status"], "counterexample")
        self.assertIn("implementation", self.call(report=original)["changed"])
        self.service.write_text(SOURCE.read_text().replace("point.Rows == 1", "point.Rows >= 0"))
        weak = self.call(name="rule")
        self.assertEqual(weak["status"], "unknown")
        self.assertEqual(weak["changed_rules"], ["staged"])
        self.assertEqual(weak["inputs"]["implementation"], original["inputs"]["implementation"])
        self.assertIn("rules", self.call(report=original)["changed"])
        self.service.write_text(SOURCE.read_text().replace("if not tx.exists", "if units and not tx.exists"))
        other = self.call(name="branch")
        self.assertEqual(other["static"]["sequential_handler"]["status"], "unknown")
        self.assertEqual(other["status"], "satisfied")
        self.service.write_text(SOURCE.read_text().replace("tx.checkpoint()", "pass"))
        missing = self.call(name="missing")
        self.assertEqual(missing["status"], "unknown")
        self.assertEqual(missing["runs"][0]["result"]["checks"]["staged"]["status"], "unknown")

    def test_null_reply_does_not_hide_ignored_cancellation(self):
        self.service.write_text(SOURCE.read_text().replace('return "reserved"', "return None"))
        report = self.call("--variant", "ignore-before")
        early = report["runs"][0]["result"]
        self.assertEqual(early["phase"], "before")
        self.assertEqual(early["boundary"], "commit")
        self.assertEqual(early["status"], "violated")
        for key in ("reply", "debit", "outbox", "boundary"):
            self.assertEqual(early["checks"][key]["status"], "violated")

    def test_audit_reports_unaffected_run_after_lost_close(self):
        original = self.call()
        original["runs"][1]["record"]["events"].pop()
        result = self.call(report=original)
        self.assertEqual(result["status"], "unknown")
        self.assertNotIn("audited", result)
        self.assertEqual(result["runs"][0], original["runs"][0])
        last = result["runs"][1]["result"]
        self.assertEqual(last["status"], "unknown")
        self.assertIn("incomplete", last["reason"])

    def test_export_refuses_partial_overlap_even_with_extra_debit(self):
        execute = protocol.execute
        damaged = []

        def observe(adapter, run, variant, traces, **kwargs):
            raw, error = execute(adapter, run, variant, traces, **kwargs)
            if variant == "stale-read" and not damaged:
                packets = [json.loads(line) for line in raw.splitlines()]
                first = next(p for p in packets if p.get("phase") == "commit")
                first["snapshot"]["outbox"] = dict(reason="read unavailable")
                raw = b"".join(json.dumps(p).encode() + b"\n" for p in packets)
                damaged.append(run)
            return raw, error

        target = self.root / "no-partial-overlap"
        args = cli.arguments(["corpus", str(EXAMPLES), "--store", str(target)])
        with patch.object(protocol, "execute", observe):
            report = cli.dispatch(args)
        self.assertEqual(len(damaged), 1)
        self.assertEqual(report["status"], "unknown")
        self.assertFalse(target.exists())

    def test_export_refuses_missing_record_despite_expected_wire(self):
        from contracts import impact_runs

        execute = impact_runs.execute
        damaged = []

        def drop_record(*args):
            run = execute(*args)
            if not damaged:
                damaged.append(run["records"].pop("A4,A1"))
            return run

        target = self.root / "no-partial-change"
        args = cli.arguments(["corpus", str(EXAMPLES), "--store", str(target)])
        with patch.object(impact_runs, "execute", drop_record):
            report = cli.dispatch(args)
        self.assertEqual(damaged[0]["status"], "satisfied")
        self.assertEqual(report["status"], "unknown")
        self.assertFalse(target.exists())

    def test_handler_cannot_commit_on_its_own(self):
        self.service.write_text(SOURCE.read_text().replace("tx.checkpoint()", "tx.db.commit()"))
        report = self.call()
        self.assertEqual(report["status"], "unknown")
        for run in report["runs"]:
            self.assertEqual(run["record"]["final"], run["record"]["initial"])
            self.assertIn("not authorized", run["record"]["error"])

    def test_bundle_is_all_or_nothing(self):
        root, target = self.root / "examples", self.root / "out"
        for name in FIXTURES:
            (root / name).parent.mkdir(exist_ok=True, parents=True)
            shutil.copyfile(EXAMPLES / name, root / name)
        args = cli.arguments(["corpus", str(root), "--store", str(target)])
        with patch("contracts.corpus.cancel", return_value={"status": "unknown"}):
            self.assertEqual(cli.dispatch(args)["pairs"], 0)
            self.assertFalse(target.exists())
        with patch("contracts.corpus.cancel", return_value=dict(
                status="satisfied", runs=[], changed_rules=[], revision="truncated")):
            self.assertEqual(cli.dispatch(args)["pairs"], 0)
            self.assertFalse(target.exists())
        program = root / "change/reserve.py"
        program.write_bytes(program.read_bytes() + b"# secret@example.invalid\n")
        with patch.object(protocol, "execute") as execute:
            self.assertEqual(cli.dispatch(args)["status"], "unknown")
            execute.assert_not_called()
        self.assertFalse(target.exists())
        program.unlink()
        self.assertEqual(cli.dispatch(args)["status"], "unknown")

    def test_blind_tasks_and_private_key(self):
        target = self.root / "local"
        args = cli.arguments(["corpus", str(EXAMPLES), "--store", str(target)])
        result = cli.dispatch(args)
        self.assertEqual(result["pairs"], 4)
        tasks = json.loads((target / result["tasks"]).read_bytes())
        key = json.loads((target / result["key"]).read_bytes())
        self.assertEqual(key["tasks"], fingerprint(tasks))
        self.assertEqual(len(key["answers"]), 8)
        for pair in tasks["pairs"]:
            answers = [key["answers"][c["id"]] for c in pair["candidates"]]
            self.assertEqual({a["status"] for a in answers}, {"satisfied", "violated"})
            self.assertEqual(len({a["revision"] for a in answers}), 2)
            self.assertTrue(all(a["verification_ns"] > 0 for a in answers))
        with self.assertRaises(ValueError):
            cli.dispatch(args)
