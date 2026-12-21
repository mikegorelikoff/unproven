"""End-to-end controls for the local Go payment contract."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


PAY = Path(__file__).resolve().parents[1] / "examples/payment/payment.go"
SOURCE = PAY.read_text()
OP = "payment.accept/v1/"
CLI = Path(sys.executable).with_name("contracts")


class PaymentCLI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name)
        cls.env = dict(os.environ, GOPROXY="off")
        cls.env.setdefault("GOCACHE", str(cls.root / "go-cache"))

    def copy(self, text):
        path = self.root / "payment.go"
        path.write_text(text)
        return path

    def run_cli(self, code, *args):
        process = subprocess.run([CLI, *args], env=self.env, capture_output=True, timeout=90)
        data = json.loads(process.stdout)
        self.assertEqual(process.returncode, code, (data, process.stderr))
        self.assertTrue(data["local"])
        return data

    def test_validate_bindings(self):
        path = self.copy(SOURCE + '\nconst fake = `// @assert exact: false`\n')
        contract, = self.run_cli(0, "validate", path)["contracts"]
        rules = {r["id"]: r for r in contract["rules"]}
        self.assertEqual(contract["function"], "Accept")
        self.assertEqual(rules[OP + "positive"]["predicate"], "req.Cents > 0")
        self.assertEqual(rules[OP + "receipt"]["dependencies"], [OP + "exact", OP + "returned"])
        point = rules[OP + "exact"]
        self.assertEqual(point["file"], str(path))
        self.assertEqual(SOURCE.splitlines()[point["line"] - 2].strip(), "paid := captureOrReplay(req)")
        self.assertEqual(SOURCE.splitlines()[point["line"]].strip(), "return paid")
        for before, after, reason in [
            ("func Accept", "\nfunc Accept", "orphan"),
            ("ensures once:", "ensures initial:", "duplicate rule"),
            ("<- exact, returned", "<- missing, returned", "missing dependencies"),
            ("ensures returned:", "ensures returned <- receipt:", "cycle"),
        ]:
            with self.subTest(reason=reason):
                result = self.run_cli(2, "validate", self.copy(SOURCE.replace(before, after)))
                self.assertRegex(result["reason"], rf"payment.go:\d+: .*{reason}")

    def test_ambiguous_entry_rejected_before_solving_or_executing(self):
        for original, body in [(SOURCE, " { return Receipt{} }"), (SOURCE, ""),
                               (SOURCE.replace("func Accept(", "func (r Request) Accept("),
                                " { return Receipt{} }")]:
            path = self.copy(original + "\nfunc Accept(req Request) Receipt" + body + "\n")
            for args in [("validate", path), ("prove", path, "--goal", "receipt"),
                         ("check-code", path, "--goal", "receipt"), ("verify", path)]:
                with self.subTest(method=original != SOURCE, body=body, command=args[0]):
                    result = self.run_cli(2, *args)
                    self.assertRegex(result["reason"], r"payment.go:\d+: .*Accept.*\d+, \d+")

    def test_restatements_and_inconsistent_premises(self):
        for alias in ("req.Cents == result.Cents", "result.Cents == req.Cents + 0",
                      "!(result.Cents != req.Cents)", "result.Cents - req.Cents == 0"):
            with self.subTest(alias=alias):
                path = self.copy(SOURCE.replace("result.Cents == paid.Cents", alias))
                result = self.run_cli(2, "prove", path, "--goal", "receipt")
                self.assertIn("repeats", result["reason"])
        indirect = SOURCE.replace("// @ensures returned:",
                                  "// @ensures copy: result.Cents == req.Cents + 0\n"
                                  "// @ensures returned <- copy:")
        result = self.run_cli(2, "prove", self.copy(indirect), "--goal", "receipt")
        self.assertIn("repeats", result["reason"])
        # A stronger, independently asserted condition may imply a weaker goal.
        path = self.copy(SOURCE.replace("receipt <- exact, returned: result.Cents == req.Cents",
                                        "receipt <- returned: result.Cents >= paid.Cents"))
        self.assertEqual(self.run_cli(0, "prove", path, "--goal", "receipt")["status"], "implied")
        for goal in ("receipt", "exact"):
            result = self.run_cli(2, "prove", PAY, "--goal", goal, "--assume", "receipt")
            self.assertIn("circular", result["reason"])
        path = self.copy(SOURCE.replace("result.Cents == paid.Cents", "paid.Cents != req.Cents"))
        result = self.run_cli(2, "prove", path, "--goal", "receipt")
        self.assertIn("inconsistent", result["reason"])

    def test_code_uses_independent_assumptions_and_excludes_effects(self):
        result = self.run_cli(0, "check-code", PAY, "--goal", "receipt")
        self.assertEqual([r["id"] for r in result["assumptions"]], [OP + "positive", OP + "exact"])
        self.assertEqual([r["id"] for r in result["obligations"]], [OP + "returned", OP + "receipt"])
        self.assertIn("captureOrReplay returns normally", " ".join(result["trust"]))
        self.assertIn("excluded", result["effects"])
        once = self.run_cli(3, "check-code", PAY, "--goal", "once")
        self.assertIn("outside this path", once["reason"])
        # Integer x >= 1 is just the precondition x > 0.
        path = self.copy(SOURCE.replace("receipt <- exact, returned: result.Cents == req.Cents",
                                        "receipt: req.Cents >= 1"))
        repeated = self.run_cli(3, "check-code", path, "--goal", "receipt")
        self.assertIn("positive repeats", repeated["reason"])

    def test_missing_observations_on_second_call(self):
        for name, changes, missing in [
            ("point", ("// @assert", "if skip { return paid }\n\t// @assert"),
             {"exact": "not visited", "returned": "paid.Cents", "receipt": "open dependencies"}),
            ("before", ("out.Encode(record)", 'if step == 2 { delete(record["facts"].(packet), "old.Paid") }\n'
                       '\t\t\tout.Encode(record)'), {"once": "old.Paid"}),
            ("journal", ("out.Encode(record)", 'if step == 2 { delete(record, "delta") }\n'
                         '\t\t\tout.Encode(record)'), {"once": "effects.Charges"}),
        ]:
            with self.subTest(name=name):
                text = SOURCE.replace(*changes)
                if name == "point":
                    text = text.replace("paid := captureOrReplay", "_, skip := ledger[req.Key]\n\tpaid := captureOrReplay")
                result = self.run_cli(3, "verify", self.copy(text))
                first, second = result["observations"]
                for rule, reason in missing.items():
                    self.assertEqual(first["rules"][rule], "satisfied")
                    self.assertEqual(second["rules"][rule], "unknown")
                    self.assertIn(reason, second["reasons"][rule])
                if name != "point":
                    for rule in ("exact", "returned", "receipt"):
                        self.assertEqual(second["rules"][rule], "satisfied")

    def test_missing_state_does_not_hide_wrong_amount(self):
        text = SOURCE.replace("paid := captureOrReplay(req)", "_, seen := ledger[req.Key]\n"
                              "\tpaid := captureOrReplay(req)\n\tif seen { paid.Cents++ }")
        path = self.copy(text.replace("out.Encode(record)",
                                      'if step == 2 { delete(record["facts"].(packet), "old.Paid") }\n'
                                      '\t\t\tout.Encode(record)'))
        result = self.run_cli(1, "verify", path)
        self.assertEqual(result["observations"][1]["rules"]["once"], "unknown")
        self.assertEqual(result["first_failure"]["id"], OP + "exact")
        self.assertEqual(result["first_failure"]["step"], 2)

    def test_replay_each_defect_with_its_original_prefix(self):
        for variant, name, step in (("duplicate-charge", "once", 2), ("wrong-amount", "exact", 1)):
            with self.subTest(variant=variant):
                report = self.run_cli(1, "verify", PAY, "--variant", variant)
                saved = self.root / "defect.json"
                saved.write_text(json.dumps(report))
                for result in (report, self.run_cli(1, "replay", PAY, saved)):
                    failure = result["first_failure"]
                    self.assertEqual(result["status"], "violated")
                    self.assertEqual(failure["id"], OP + name)
                    self.assertEqual(failure["step"], step)
                    self.assertEqual(failure["reason"], "predicate false")
                    self.assertEqual(result["reproducer"]["steps"], [{"key": "K", "cents": 1500}] * step)
                    if name == "once":
                        self.assertEqual(failure["facts"]["result.Cents"], 1500)
                        self.assertTrue(failure["facts"]["old.Paid"])
                        self.assertEqual(failure["observation"]["delta"], [1500])
                    else:
                        self.assertEqual(failure["facts"]["paid.Cents"], 1501)
                        self.assertEqual(failure["facts"]["req.Cents"], 1500)

    def test_rule_and_body_changes_invalidate_both_reports(self):
        code = self.run_cli(0, "check-code", PAY, "--goal", "receipt")
        run = self.run_cli(0, "verify", PAY)
        reports = [self.root / "code.json", self.root / "run.json"]
        for path, data in zip(reports, (code, run)):
            path.write_text(json.dumps(data))
        for changed_rule, text in [
            (True, SOURCE.replace("paid.Cents == req.Cents", "paid.Cents >= req.Cents")),
            (False, SOURCE.replace("\treturn paid\n}\n\ntype packet",
                                   "\treturn Receipt{Cents: paid.Cents + 1}\n}\n\ntype packet")),
        ]:
            with self.subTest(changed_rule=changed_rule):
                source = self.copy(text)
                diff = self.run_cli(1, "diff", PAY, source)
                self.assertEqual(list(diff["changed_rules"]), [OP + "exact"] if changed_rule else [])
                self.assertEqual(diff["dependents"], [OP + "receipt"] if changed_rule else [])
                self.assertEqual(diff["implementation_changed"], not changed_rule)
                for report in reports:
                    self.assertEqual(self.run_cli(4, "replay", source, report)["status"], "stale")
