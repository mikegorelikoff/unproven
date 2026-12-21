"""Exercise the installed, non-publishing reserve acceptance command."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
CLI = Path(sys.executable).with_name("contracts")
FILES = ("reserve.py", "reserve.ts", "requirements.json")
DUP, CONFLICT = "duplicate-event", "ignore-conflict"
INV, REQ2 = "reserve/v1/INV-1", "reserve/v1/REQ-2"


def fixture(root):
    protected = shutil.copytree(EXAMPLES / "acceptance", root / "protected")
    build = root / "build"
    build.mkdir()
    for name in FILES:
        shutil.copy(EXAMPLES / "reserve" / name, build / name)
    return protected / "plan.json", build


class Acceptance(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        root = Path(temp.name)
        plan, build = fixture(root)
        result = subprocess.run([CLI, "accept", plan, build, "--cost-micros", "1250",
                                 "--blind-output", "blind.json"], cwd=root, capture_output=True, timeout=30)
        cls.original = result.stdout
        if result.returncode or result.stderr:
            raise AssertionError((result.stderr, cls.original[:1200]))
        cls.blind = json.loads((root / "blind.json").read_bytes())
        for name in FILES:
            if (build / name).read_bytes() != (EXAMPLES / "reserve" / name).read_bytes():
                raise AssertionError("build changed")

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.plan, self.build = fixture(self.root)
        self.py = self.build / "reserve.py"
        self.ts = self.build / "reserve.ts"
        self.command = [CLI, "accept", self.plan, self.build]

    def cli(self, code, *options):
        command = self.command + list(options)
        if "--check" not in options:
            command += ["--cost-micros", "345"]
        result = subprocess.run(command, cwd=self.root, timeout=30, capture_output=True)
        self.assertEqual(result.stderr, b"")
        report = json.loads(result.stdout)
        self.assertEqual(result.returncode, code, (report["status"], report.get("reason")))
        self.assertTrue(report["local"])
        self.assertFalse(report["ci_eligible"] or report["code_checked"])
        self.assertEqual(report["owner_decision"]["status"], "pending")
        if code or "--check" in options:
            self.assertFalse(report["experiment_passed"])
        return report

    def audit(self, report, code=3):
        path = self.root / "archive.json"
        path.write_text(json.dumps(report))
        return self.cli(code, "--check", path)

    def test_exact_fresh_build_and_two_independent_passes(self):
        report = json.loads(self.original)
        self.assertTrue(report["experiment_passed"])
        self.assertFalse(report["ci_eligible"] or report["code_checked"])
        self.assertEqual(report["owner_decision"]["status"], "pending")
        self.assertEqual(report["inputs"], report["final_inputs"])
        self.assertEqual(report["score"], {"matched": 16, "total": 16})
        self.assertEqual(len(report["runs"]), 2)
        self.assertEqual(len(report["pairs"]), 16)
        for pair in report["pairs"]:
            a, b = pair["outcomes"]
            self.assertNotEqual(a["run"], b["run"])
            self.assertEqual(a["scope"], b["scope"])
            for observation in (a, b):
                self.assertEqual(observation["status"], pair["expected"]["status"])
                self.assertEqual(observation["method"], "bounded-samples")
                self.assertEqual(observation["scope"]["operation"], "reserve/v1")
                self.assertGreater(observation["hits"], 0)
        ids = set()
        for run in report["runs"]:
            ids.add(run["run"])
            for lang in ("python", "typescript"):
                cases = run["samples"][lang]
                ids.update(c["run"] for c in cases.values())
                app = cases["control"]["summary"]
                self.assertEqual((app["completed_traces"], app["observed_steps"], app["failed_traces"]),
                                 (258, 726, 0))
                for variant, goal in ((DUP, INV), (CONFLICT, REQ2)):
                    failure = cases[variant]["summary"]["first_failure"]
                    self.assertEqual((failure["id"], failure["cause"], failure["step"]), (goal, variant, 2))
        self.assertEqual(len(ids), 14)
        result = self.audit(report, 0)
        self.assertEqual(result["status"], "valid")
        self.assertNotIn("blind", result)

    def test_success_and_time_limit_only_export_allowlisted_fields(self):
        result = self.cli(3, "--timeout", "--blind-output", "timeout.json")
        self.assertEqual(result["runs"], [])
        timeout = json.loads((self.root / "timeout.json").read_bytes())
        self.assertNotEqual(timeout["session"], self.blind["session"])
        for item, outcome, cost in ((self.blind, "passed", 1250), (timeout, "timeout", 345)):
            self.assertRegex(item["session"], r"^[0-9a-f]{32}$")
            self.assertEqual(item, {"session": item["session"], "cost_micros": cost, "outcome": outcome})

    def test_only_duplicate_repaired_fails_on_quantity_in_both_languages(self):
        self.py.write_text(self.py.read_text().replace(
            'return "reserved" if variant == "ignore-conflict" else "conflict"', 'return "reserved"'))
        self.ts.write_text(self.ts.read_text().replace("else if (variant !== 'ignore-conflict')",
                                                      "else if (false)"))
        report = self.cli(1)
        self.assertEqual(report["blind"]["outcome"], "failed")
        self.assertEqual(report["score"], {"matched": 14, "total": 16})
        for lang in ("python", "typescript"):
            self.assertTrue(report["changes"]["programs"][lang]["body_changed"])
            for run in report["runs"]:
                summary = run["samples"][lang]["control"]["summary"]
                self.assertEqual((summary["traces"], summary["failed_traces"]), (258, 116))
                self.assertEqual({f["id"] for f in summary["failures"]}, {REQ2})
                first = summary["first_failure"]
                self.assertEqual([a["units"] for a in first["steps"]], [1, 2])
                self.assertEqual((first["expected"], first["observed"]), ("conflict", "reserved"))
        self.assertEqual(self.audit(json.loads(self.original), 4)["status"], "stale")

    def test_controls_cannot_be_switched_off_by_the_application(self):
        self.py.write_text(self.py.read_text().replace('if variant == "duplicate-event":', 'if False:'))
        self.ts.write_text(self.ts.read_text().replace("else if (variant !== 'ignore-conflict')", "else"))
        report = self.cli(0)
        self.assertTrue(report["experiment_passed"])
        self.assertEqual(report["score"]["matched"], 16)
        for run in report["runs"]:
            for language in ("python", "typescript"):
                samples = run["samples"][language]
                for variant in (DUP, CONFLICT):
                    self.assertNotEqual(samples[variant]["summary"]["source"], samples["control"]["summary"]["source"])

    def test_candidate_cannot_change_requirements_rules_or_observer(self):
        requirement = self.build / "requirements.json"
        requirement.write_bytes(requirement.read_bytes() + b"\n")
        report = self.cli(2)
        self.assertTrue(report["changes"]["requirements_changed"])
        self.assertFalse(report["runs"])
        shutil.copy(EXAMPLES / "reserve" / requirement.name, requirement)
        src = self.py.read_text()
        line = next(s for s in src.splitlines(keepends=True) if "@case INV-1" in s)
        for changed in ("", line.replace("Count == 0", "Count >= 0")):
            self.py.write_text(src.replace(line, changed))
            result = self.cli(2)
            changes = result["changes"]["programs"]["python"]
            self.assertEqual(list(changes["changed_rules"]), [INV])
            self.assertFalse(changes["body_changed"] or changes["observer_changed"])
            self.assertFalse(result["runs"])
        self.py.write_text(src.replace("before = list(state", "before = tuple(state"))
        result = self.cli(2)
        self.assertTrue(result["changes"]["programs"]["python"]["observer_changed"])
        self.assertFalse(result["changes"]["programs"]["python"]["body_changed"])
        self.assertFalse(result["runs"])

    def test_protected_plan_is_complete_and_separate(self):
        for field, value in (("coverage", {"traces": 1}), ("obligations", [INV]), ("controls", {}),
                             ("method", "prove"), ("verifier", "candidate"), ("runs", True),
                             ("languages", ["python"]), ("baseline", {}), ("protocol", True)):
            with self.subTest(field=field):
                plan = json.loads((EXAMPLES / "acceptance/plan.json").read_bytes())
                plan[field] = value
                self.plan.write_text(json.dumps(plan))
                report = self.cli(2)
                self.assertIn(field, report["reason"])
                self.assertEqual(report["runs"], [])
        self.plan.write_text("{}")
        self.assertIn("empty plan", self.cli(2)["reason"])
        self.plan.write_bytes((EXAMPLES / "acceptance/plan.json").read_bytes())
        self.py.unlink()
        self.py.symlink_to(self.plan.parent / "reserve.py")
        self.assertIn("separate", self.cli(2)["reason"])
        self.py.unlink()
        shutil.copy(EXAMPLES / "reserve/reserve.py", self.py)
        (self.plan.parent / "reserve.ts").write_text(self.ts.read_text() + "\n")
        self.assertIn("protected reference", self.cli(2)["reason"])

    def test_manual_and_code_requirements_fail_closed(self):
        for field, reason in (("require_manual", "manual decision"), ("require_code", "operations and paths")):
            plan = json.loads((EXAMPLES / "acceptance/plan.json").read_bytes())
            plan[field] = True
            self.plan.write_text(json.dumps(plan))
            self.assertIn(reason, self.cli(3)["reason"])
            self.assertEqual(self.audit(json.loads(self.original), 4)["status"], "stale")

    def test_final_version_check_on_real_installed_command(self):
        # Synchronize an external edit after the first actual invocation.
        ready, resume = self.root / "ready", self.root / "resume"
        body = (f"    import pathlib, time\n    marker = pathlib.Path({str(ready)!r})\n"
                f"    if not marker.exists():\n        marker.touch()\n"
                f"        while not pathlib.Path({str(resume)!r}).exists():\n            time.sleep(.005)\n")
        src = self.py.read_text()
        for target, key in ((self.plan, "plan"), (self.ts, "build")):
            self.py.write_text(src.replace("    if key in", body + "    if key in", 1))
            original = target.read_bytes()
            with subprocess.Popen([*self.command, "--cost-micros", "0"], cwd=self.root,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
                try:
                    deadline = time.monotonic() + 8
                    while not ready.exists() and proc.poll() is None and time.monotonic() < deadline:
                        time.sleep(.01)
                    self.assertTrue(ready.exists())
                    target.write_bytes(original + b"\n")
                finally:
                    resume.touch()
                    out, err = proc.communicate(timeout=30)
            self.assertEqual((proc.returncode, err), (4, b""))
            report = json.loads(out)
            self.assertEqual(report["score"]["matched"], 16)
            self.assertNotEqual(report["inputs"][key], report["final_inputs"][key])
            self.assertEqual(report["status"], "stale")
            self.assertFalse(report["experiment_passed"])
            self.assertEqual(report["blind"]["outcome"], "failed")
            target.write_bytes(original)
            ready.unlink()
            resume.unlink()

    def test_crash_and_zero_exit_without_evidence(self):
        src = self.py.read_text()
        for code, reason in ((0, "missing observe"), (1, "adapter exit 1")):
            self.py.write_text(src.replace("    if key in", f"    sys.exit({code})\n    if key in", 1))
            result = self.cli(3)
            self.assertIn(reason, result["reason"])
            self.assertEqual(result["runs"][0]["samples"]["python"]["control"]["summary"]["observed_steps"], 0)

    def test_missing_and_reused_evidence_stays_in_denominator(self):
        for index in (0, 6, 15):
            report = json.loads(self.original)
            omitted = report["runs"][1]["records"].pop(index)
            result = self.audit(report)
            self.assertEqual(result["score"], {"matched": 15, "total": 16})
            pair, = [pair for pair in result["pairs"] if pair["errors"]]
            self.assertEqual(pair["id"], omitted["id"])
            self.assertIsNone(pair["outcomes"][1])
        report = json.loads(self.original)
        report["runs"][1] = report["runs"][0]
        self.assertIn("repeated run", self.audit(report)["reason"])
        self.assertIn("empty", self.audit({}, 2)["reason"])
        report["runs"] = report["runs"][:1]
        self.assertEqual(self.audit(report)["score"]["matched"], 0)

    def test_saved_records_are_checked_against_observations(self):
        for field, value, code in (("method", "prove", 3), ("method", "check-code", 3), ("scope", {}, 3),
                                   ("status", "unknown", 3), ("status", "stale", 4), ("hits", True, 3)):
            with self.subTest(field=field, value=value):
                report = json.loads(self.original)
                report["runs"][1]["records"][0][field] = value
                result = self.audit(report, code)
                self.assertEqual(result["score"]["matched"], 15)
                self.assertIn(value if field == "status" else field, result["reason"])
        for field, value in (("cause", "other"), ("id", REQ2), ("step", 1)):
            report = json.loads(self.original)
            record = next(r for r in report["runs"][1]["records"] if r["variant"] == DUP)
            record["failure"][field] = value
            self.assertIn("failure", self.audit(report)["reason"])

    def test_hidden_snapshot_change_or_missing_packet_invalidates_evidence(self):
        for variant, change in (
                ("control", lambda p: p.update(reply="conflict")),
                ("control", lambda p: p["facts"].update({"new.Units": True})),
                ("control", lambda p: p.pop("events_before")),
                (DUP, lambda p: p.update(events=["A"], delta=[])),
                (CONFLICT, lambda p: p["facts"].update({"new.Stock": 1}))):
            with self.subTest(variant=variant):
                report = json.loads(self.original)
                sample = report["runs"][0]["samples"]["python"][variant]
                packets = [json.loads(line) for line in sample["wire"].splitlines()]
                packet = [p for p in packets if p["type"] == "observe"][0 if variant == "control" else 1]
                change(packet)
                sample["wire"] = "".join(json.dumps(p) + "\n" for p in packets)
                result = self.audit(report)
                self.assertLess(result["score"]["matched"], 16)
        report = json.loads(self.original)
        sample = report["runs"][1]["samples"]["typescript"]["control"]
        sample["wire"] = sample["wire"].rsplit("\n", 2)[0] + "\n"
        self.assertIn("summary", self.audit(report)["reason"])
        report = json.loads(self.original)
        report["pairs"][0]["outcomes"][1]["status"] = "violated"
        self.assertIn("pairs", self.audit(report, 2)["reason"])

    def test_journal_loss_leaves_independent_obligations_intact(self):
        report = json.loads(self.original)
        sample = report["runs"][1]["samples"]["python"]["control"]
        packets = [json.loads(line) for line in sample["wire"].splitlines()]
        packets[-2].pop("events")
        sample["wire"] = "".join(json.dumps(p) + "\n" for p in packets)
        result = self.audit(report)
        self.assertEqual(result["score"], {"matched": 15, "total": 16})
        missing, = [p for p in result["pairs"] if p["errors"]]
        self.assertEqual(missing["id"], "reserve/v1/REQ-3")

    def test_last_snapshot_loss_only_blocks_the_consumer(self):
        report = json.loads(self.original)
        sample = report["runs"][1]["samples"]["python"]["control"]
        packets = [json.loads(line) for line in sample["wire"].splitlines()]
        del packets[-2]["facts"]["new.Other"]
        sample["wire"] = "".join(json.dumps(p) + "\n" for p in packets)
        result = self.audit(report)
        self.assertEqual(result["score"], {"matched": 15, "total": 16})
        missing, = [p for p in result["pairs"] if p["errors"]]
        self.assertEqual(missing["id"], "reserve/v1/other")

    def test_earlier_stock_error_is_not_a_repeat_violation(self):
        src = self.py.read_text()
        self.py.write_text(src.replace('state["stock"] -= units', 'state["stock"] -= units + 1'))
        result = self.cli(1)
        for run in result["runs"]:
            rules = {r["id"]: r for r in run["records"]
                     if r["language"] == "python" and r["variant"] == "control"}
            # A1,A1 preserves the wrong stock correctly. On A2,B1,B1 the
            # second key is never accepted, so that replay cannot be checked.
            self.assertEqual(rules[INV]["status"], "unknown")
            self.assertEqual(rules[INV]["reason"], "planned case not reached")
            self.assertIsNone(rules[INV]["counterexample"])
            self.assertEqual(rules["reserve/v1/REQ-1"]["counterexample"], {"trace": 1, "step": 1})
        result["score"]["matched"] = 16
        result["experiment_passed"] = True
        del result["final_inputs"]
        audited = self.audit(result, 4)
        self.assertIn("final inputs", audited["reason"])
        for field in ("score", "experiment_passed"):
            self.assertTrue(any(field in issue for issue in audited["archive_issues"]))
        # Restrict the fault to reserving the second key. A1,B1,B1 now
        # exercises the bad stock and every planned replay is still reachable.
        self.py.write_text(src.replace('state["stock"] -= units',
                                       'state["stock"] -= units + int(bool(state["accepted"]))'))
        for run in self.cli(1)["runs"]:
            rules = {r["id"]: r for r in run["records"]
                     if r["language"] == "python" and r["variant"] == "control"}
            self.assertEqual(rules[INV]["status"], "satisfied")
            self.assertEqual(rules["reserve/v1/REQ-1"]["counterexample"], {"trace": 10, "step": 2})

    def test_archive_requires_both_grammars_files_and_session_metadata(self):
        for key in ("local", "timestamp", "blind"):
            report = json.loads(self.original)
            del report[key]
            self.assertTrue(self.audit(report, 2)["archive_issues"])
        report = json.loads(self.original)
        report["blind"]["label"] = "variant"
        self.assertIn("blind", self.audit(report, 2)["reason"])
        report = json.loads(self.original)
        report["inputs"]["dependencies"]["tree-sitter-typescript"] += "-prior"
        self.assertEqual(self.audit(report, 4)["status"], "stale")
        self.ts.unlink()
        self.assertEqual(self.audit(json.loads(self.original), 4)["status"], "stale")
        self.ts.symlink_to(self.plan.parent / "reserve.ts")
        self.assertEqual(self.audit(json.loads(self.original), 4)["status"], "stale")

    def test_export_failure_preserves_cost_and_session(self):
        path = self.root / "already.json"
        path.write_text("unchanged")
        result = self.cli(2, "--timeout", "--blind-output", path)
        self.assertIn("export_error", result)
        self.assertEqual(result["blind"]["outcome"], "timeout")
        self.assertEqual(result["blind"]["cost_micros"], 345)
        process = subprocess.run([*self.command, "--cost-micros", "700", "--blind-output", path],
                                 cwd=self.root, timeout=30, capture_output=True)
        self.assertEqual(process.returncode, 2)
        completed = json.loads(process.stdout)
        self.assertIn("export_error", completed)
        self.assertEqual(len(completed["runs"]), 2)
        self.assertEqual(completed["blind"]["outcome"], "passed")
        self.assertEqual(completed["blind"]["cost_micros"], 700)
        self.assertEqual(path.read_text(), "unchanged")

    def test_truncated_utf8_does_not_replace_adapter_timeout(self):
        from unittest.mock import patch
        from contracts import accept_checks
        from contracts.accept import _outcome
        plan = dict(languages=["python"], controls={})
        with patch("contracts.protocol.execute", return_value=(b'{"complete":true}\n\xd0', "adapter timeout")):
            run = accept_checks.collect(plan, {}, {"python": object()})
        sample = run["samples"]["python"]["control"]
        self.assertEqual(sample["wire"], '{"complete":true}\n')
        self.assertEqual(sample["execution_error"], "adapter timeout")
        self.assertEqual(_outcome({"runs": [run], "experiment_passed": False}), "timeout")
