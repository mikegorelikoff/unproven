"""Paired calls and actual fresh-process replays through the installed command."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from contracts import protocol
from contracts.reserve import run_sample
from contracts.samples import RESERVE
from contracts.source import parse_source


EXAMPLES = Path(__file__).resolve().parents[1] / "examples/reserve"
PY, TS, REQ = (EXAMPLES / name for name in ("reserve.py", "reserve.ts", "requirements.json"))
CLI = Path(sys.executable).with_name("contracts")
SOURCE = PY.read_text()
LANGUAGES = ("python", "typescript")
DUP, CONFLICT = "duplicate-event", "ignore-conflict"
A1, A2 = dict(key="A", units=1), dict(key="A", units=2)


class Comparison(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def write(self, name, content):
        path = self.root / name
        path.write_text(content if isinstance(content, str) else json.dumps(content))
        return path

    def cli(self, exit_code, *extra, reference=PY, python=PY, requirements=REQ, env=None):
        command = [CLI, "compare", reference, "--requirements", requirements,
                   "--python", python, "--typescript", TS, *extra]
        proc = subprocess.run(command, cwd=self.root, timeout=30, capture_output=True, env=env)
        self.assertEqual(proc.stderr, b"")
        self.assertEqual(len(proc.stdout.splitlines()), 1)
        result = json.loads(proc.stdout)
        self.assertEqual(proc.returncode, exit_code, (result["status"], result.get("reason")))
        self.assertTrue(result["local"])
        if exit_code != 2:
            self.assertFalse(result["ci_eligible"] or result["code_checked"])
        return result

    def test_controls_seeds_and_explicit_replay(self):
        reference = self.write("spec.py", 'raise RuntimeError("do not run")\n' + SOURCE)
        result = self.cli(3, "--variant", "all", reference=reference)
        model = result["reference"]
        self.assertEqual((model["pairs"], model["owner_decision"]["status"]), (48, "pending"))
        self.assertFalse(model["executed"])
        for lang in LANGUAGES:
            self.assertEqual(result["scores"][lang], {"localized": 2, "total": 2})
            runs = result["results"][lang]
            control = runs["control"]
            self.assertEqual(control["status"], "satisfied")
            self.assertEqual(control["completed_traces"], 258)
            for variant, count in (("control", 0), (DUP, 62), (CONFLICT, 116), ("missing-journal", 0)):
                run = runs[variant]
                self.assertEqual(run["reference"], model["fingerprint"])
                self.assertEqual((run["traces"], run["steps"], run["observed_steps"]), (258, 726, 726))
                self.assertEqual(run["failed_traces"], count)
                self.assertEqual(run["unknown_traces"], 258 if variant == "missing-journal" else 0)
                self.assertEqual(len({f["trace"] for f in run["failures"]}), count)
                for record in run["records"]:
                    packet = record["observation"]
                    self.assertEqual(packet["run"], run["run"])
                    self.assertEqual(packet["call"], f'{record["trace"]}:{record["step"]}')
                    self.assertEqual(record["expected"]["status"], "valid")
            pair = control["records"][6:8]
            self.assertEqual([r["action"] for r in pair], [A1, A1])
            self.assertEqual([r["actual"]["reply"] for r in pair], ["reserved"] * 2)
            self.assertEqual([r["actual"]["delta"] for r in pair], [["A"], []])
            self.assertEqual([r["actual"]["before"]["stock"] for r in pair], [3, 2])
            self.assertEqual([r["actual"]["after"] for r in pair], [dict(stock=2, accepted={"A": 1})] * 2)
            self.assertEqual(control["records"][8]["actual"]["before"], dict(stock=3, accepted={}))
            self.assertEqual(runs[DUP]["records"][7]["observation"]["events"], ["A", "A"])
            missing = runs["missing-journal"]["records"][7]["checks"]
            self.assertEqual(missing["delta"]["status"], "unknown")
            self.assertEqual(missing["reply"]["status"], "satisfied")
            for variant, rule, action, expected, actual in (
                    (DUP, "INV-1", A1, [], ["A"]), (CONFLICT, "REQ-2", A2, "conflict", "reserved")):
                run = runs[variant]
                first = run["first_failure"]
                self.assertEqual((first["id"], first["step"], first["steps"]),
                                 ("reserve/v1/" + rule, 2, [A1, action]))
                self.assertEqual((first["expected"], first["observed"]), (expected, actual))
                measurement = run["localization"]
                self.assertTrue(measurement["credited"] and measurement["replay"]["reproduced"])
                self.assertNotEqual(measurement["replay"]["run"], run["run"])
                self.assertEqual(measurement["replay"]["observed_steps"], 2)

        result["files"]["python"] = str(reference)  # Saved paths must never select executable files.
        saved = self.write("all.json", result)
        replay = self.cli(1, "--replay", saved, reference=reference)
        for lang in LANGUAGES:
            self.assertEqual(set(replay["results"][lang]), {DUP, CONFLICT})
            for variant, repeat in replay["results"][lang].items():
                self.assertTrue(repeat["reproduced"])
                self.assertEqual(repeat["previous_run"], result["results"][lang][variant]["run"])
                self.assertEqual(repeat["observed_steps"], 2)
                self.assertEqual(repeat["records"][0]["actual"]["before"]["stock"], 3)
        changed = self.write("new.py", SOURCE + "\n")
        for mutation in (dict(python=changed), dict(requirements=self.write("req.json", REQ.read_text() + "\n"))):
            self.assertEqual(self.cli(4, "--replay", saved, reference=reference, **mutation)["results"], {})
        result["results"]["typescript"][DUP]["reproducer"]["steps"][0] = A2
        self.cli(4, "--replay", self.write("tampered.json", result), reference=reference)

    def test_control_and_program_revision_changes_do_not_redefine_candidate(self):
        original = self.cli(0)
        self.assertEqual(list(original["results"]["python"]), ["control"])
        path = self.write("changed.py", SOURCE.replace('if variant == "duplicate-event":', "if True:"))
        changed = self.cli(1, "--previous", self.write("before.json", original), python=path)
        previous = changed["previous"]
        self.assertEqual(previous["status"], "stale")
        self.assertTrue(previous["programs"]["python"]["implementation_changed"])
        self.assertEqual(previous["programs"]["python"]["changed_rules"], [])
        weakened = path.read_text().replace("new.Units == old.Units && effects.Count == 0",
                                             "new.Units == old.Units && effects.Count >= 0", 1)
        edited = self.cli(1, "--previous", self.write("changed.json", changed),
                          python=self.write("edited.py", weakened))
        drift = edited["previous"]["programs"]["python"]
        self.assertFalse(drift["implementation_changed"])
        self.assertEqual(drift["changed_rules"], ["reserve/v1/INV-1"])
        for run in (changed, edited):
            self.assertEqual(run["reference"], original["reference"])
            failure = run["results"]["python"]["control"]["first_failure"]
            self.assertEqual((failure["expected"], failure["observed"], failure["step"]), ([], ["A"], 2))

    def test_missing_transition_and_independent_expected_state(self):
        gap = self.write("gap.py", "\n".join(line for line in SOURCE.splitlines() if "@case REQ-3" not in line))
        result = self.cli(3, reference=gap)
        for lang in LANGUAGES:
            row = result["results"][lang]["control"]["records"][2]
            self.assertEqual(row["action"], dict(key="A", units=4))
            self.assertEqual(row["observation"]["reply"], "insufficient")
            self.assertEqual(row["checks"]["reply"]["status"], "unknown")
            self.assertIn("no matching", row["expected"]["reason"])
        path = self.write("stock.py", SOURCE.replace('state["stock"] -= units', "pass"))
        result = self.cli(1, python=path)["results"]["python"]["control"]
        second = result["records"][7]
        self.assertEqual(second["expected"]["before"]["stock"], 2)
        self.assertEqual(second["actual"]["before"]["stock"], 3)
        self.assertEqual(second["checks"]["before"]["status"], "violated")
        self.assertEqual(result["first_failure"]["field"], "after")

    def test_partial_journal_and_conflict(self):
        path = self.write("broken.py", SOURCE.replace('return "reserved" if variant',
                            'state["events"].clear()\n            return "reserved" if variant'))
        result = self.cli(3, "--variant", CONFLICT, python=path)["results"]["python"][CONFLICT]
        checks = result["records"][9]["checks"]
        self.assertEqual(checks["reply"]["status"], "violated")
        self.assertEqual(checks["delta"]["status"], "unknown")
        self.assertIn("prefix", checks["delta"]["reason"])
        self.assertEqual(result["first_failure"]["cause"], CONFLICT)
        self.assertFalse(result["localization"]["credited"])

    def test_scoring_wrong_obligation(self):
        reference = self.write("renamed.py", SOURCE.replace("@case INV-1:", "@case ALT:"))
        req = self.write("renamed.json", REQ.read_text().replace('"clause": "INV-1"', '"clause": "ALT"'))
        result = self.cli(3, "--variant", "all", reference=reference, requirements=req)
        for lang in LANGUAGES:
            self.assertEqual(result["scores"][lang], {"localized": 1, "total": 2})
            self.assertIn("unexpected id", result["results"][lang][DUP]["localization"]["reason"])

    def test_scoring_wrong_cause_unreproducible_and_crash(self):
        for changed, reason in [
                (SOURCE.replace('state["events"].append(key)', 'return "insufficient"', 1), "unexpected cause"),
                (SOURCE.replace('trace["variant"])',
                    '"control" if number == 1 and trace["variant"] == "duplicate-event" else trace["variant"])'),
                 "not reproduced"),
                (SOURCE.replace("emit(**observation)", 'emit(**observation)\n'
                    '            if trace["variant"] == "duplicate-event" and number == 7 and step == 2:\n'
                    '                sys.exit(7)'), "adapter exit")]:
            with self.subTest(reason=reason):
                result = self.cli(3, "--variant", "all", python=self.write("seed.py", changed))
                self.assertEqual(result["scores"]["python"], {"localized": 1, "total": 2})
                self.assertEqual(result["scores"]["typescript"], {"localized": 2, "total": 2})
                run = result["results"]["python"][DUP]
                self.assertEqual(run["first_failure"]["id"], "reserve/v1/INV-1")
                self.assertIn(reason, run["localization"]["reason"])
                if reason == "adapter exit":
                    self.assertEqual(run["status"], "unknown")
                    self.assertEqual(run["observed_steps"], 8)
                    self.assertIsNone(run["records"][8]["observation"])
                else:
                    self.assertEqual(run["failed_traces"], 62)

    def test_reject_invalid_variants_or_wrong_language(self):
        self.cli(2, "--variant", DUP, "--variant", CONFLICT)
        self.cli(2, "--variant", "custom")
        self.cli(2, python=TS)

    def test_unreliable_protocol_cannot_supply_a_different_call(self):
        source = parse_source(PY)
        traces = RESERVE.traces[:1]
        run = "run"
        raw, failure = protocol.execute(source, run, "control", traces)
        self.assertIsNone(failure)
        header, reset, observe, close = [json.loads(p) for p in raw.splitlines()]
        expected = dict(status="valid", before=dict(stock=3, accepted={}), after=dict(stock=2, accepted={"A": 1}),
                        reply="reserved", delta=["A"], rule="reserve/v1/REQ-1")
        plan = {(("A", 1),): [expected]}
        for middle, reason in (([observe], "reset"), ([reset], "observe"),
                               ([reset, dict(observe, call="1:2")], "call"),
                               ([reset, dict(observe, complete=False)], "complete")):
            data = b"".join(json.dumps(p).encode() + b"\n" for p in [header, *middle, close])
            with self.subTest(reason=reason), patch("contracts.reserve.uuid4") as uid, \
                    patch.object(protocol, "execute", return_value=(data, None)):
                uid.return_value.hex = run
                result = run_sample(source, "control", dict(reason=None, fingerprint="v1", rules=[]), plan, traces)
                self.assertEqual(result["status"], "unknown")
                self.assertIsNone(result["records"][0]["observation"])
                self.assertIn(reason, result["records"][0]["checks"]["reply"]["reason"])

    def test_shared_postcondition_and_unexpected_first_event(self):
        path = self.write("other.py", SOURCE.replace('state["stock"] -= units',
            'state["accepted"].clear()\n        state["stock"] -= units'))
        failure = self.cli(1, python=path)["results"]["python"]["control"]["first_failure"]
        self.assertEqual(failure["steps"], [A1, {"key": "B", "units": 1}])
        self.assertEqual(failure["id"], "reserve/v1/other")
        path = self.write("extra.py", SOURCE.replace('return "insufficient"',
            'state["events"].append(key)\n        return "insufficient"'))
        first = self.cli(1, python=path)["results"]["python"]["control"]["first_failure"]
        self.assertEqual(first["steps"], [{"key": "A", "units": 4}])
        self.assertEqual(first["cause"], "delta mismatch")

    def test_duplicate_packet_and_uncertain_before(self):
        path = self.write("duplicate.py", SOURCE.replace("emit(**observation)", 'emit(**observation)\n'
            '            if number == 258 and step == 3: emit(**dict(observation, reply="reserved"))'))
        run = self.cli(3, python=path)["results"]["python"]["control"]
        self.assertEqual((run["unknown_traces"], run["completed_traces"]), (1, 257))
        self.assertEqual(run["records"][-1]["checks"]["reply"]["status"], "unknown")
        for code in ('if step == 2: state["accepted"].clear()', 'if step == 1: del facts["new.Stock"]'):
            path = self.write("drift.py", SOURCE.replace('emit(**observation)', code + '\n            emit(**observation)')
                              if 'del facts' in code else SOURCE.replace('key = action["key"]',
                              code + '\n            key = action["key"]'))
            run = self.cli(3, python=path)["results"]["python"]["control"]
            self.assertIsNone(run["first_failure"])
            self.assertEqual(run["records"][9]["checks"]["reply"]["status"], "unknown")

    def test_environment_and_transitive_drift(self):
        code = SOURCE.replace('return "reserved"\n',
            'return "conflict" if __import__("os").getenv("CHANGE_RESERVE") else "reserved"\n')
        code = code.replace("@case REQ-1:", "@case REQ-1 <- other:").replace("@case INV-1:", "@case INV-1 <- REQ-1:")
        path = self.write("dep.py", code)
        saved = self.write("run.json", self.cli(1, "--variant", DUP, python=path))
        self.cli(1, "--replay", saved, python=path, env=dict(os.environ, CHANGE_RESERVE="1"))
        self.cli(4, "--replay", saved, python=path, env=dict(os.environ, PATH=os.environ["PATH"] + ":/tmp/none"))
        changed = self.write("changed.py", code.replace("!first ||", "true ||")
                                             .replace("new.Other == old.Other", "new.Other >= old.Other"))
        drift = self.cli(0, "--previous", saved, python=changed)["previous"]["programs"]["python"]
        self.assertEqual(drift["dependents"], ["reserve/v1/INV-1", "reserve/v1/REQ-1"])
        initial = self.write("initial.py", code.replace("!first ||", "true ||"))
        drift = self.cli(0, "--previous", saved, python=initial)["previous"]["programs"]["python"]
        self.assertIn("reserve/v1/other", drift["dependents"])
