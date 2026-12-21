"""Run the portable agent interface as an external SDD workflow."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "skills/unproven/scripts/sdd.py"
PROGRAM = """# @contract amount/v1
# @ensures exact: result == x
def amount(x):
    return x
"""


class Workflow(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "amount.py"
        self.source.write_text(PROGRAM)
        self.spec = self.root / "story.md"
        self.spec.write_text("AC-1. Keep the amount.\nAC-2. Delivery is audited.")
        self.task = dict(version=1, spec="story.md", checks=[
            dict(id="AC-1", quote="Keep the amount.", source="amount.py",
                 goal="amount/v1/exact", method="code")])
        self.save()

    def save(self):
        (self.root / "task.json").write_text(json.dumps(self.task))

    def call(self, cmd, expected, *args):
        env = dict(os.environ)
        env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env["PATH"]
        p = subprocess.run([sys.executable, SCRIPT, cmd, "task.json", "state.json", *args],
                           cwd=self.root, env=env, capture_output=True, timeout=60)
        self.assertEqual(p.stderr, b"")
        data = json.loads(p.stdout)
        self.assertEqual(p.returncode, expected, data)
        self.assertTrue(data["local"])
        self.assertFalse(data["ci_eligible"] or data["owner_approved"])
        self.assertEqual(data["scope"], "mapped goals only")
        return data

    def bind(self):
        self.pin = self.call("bind", 0)["pin"]

    def check(self, code, *extra):
        return self.call("check", code, "--pin", self.pin, *extra)

    def test_bad_body_repair_then_unsupported_path(self):
        self.source.write_text(PROGRAM.replace("return x", "return x + 1"))
        self.bind()
        broken = self.check(1)
        self.assertEqual(broken["next_action"], "fix_code")
        self.assertIn("witness", broken["checks"][0]["evidence"])
        self.source.write_text(PROGRAM)
        good = self.check(0)
        self.assertTrue(good["changes"]["amount.py"]["implementation_changed"])
        self.assertEqual(good["checks"][0]["evidence"]["status"], "conditional")
        self.source.write_text(PROGRAM.replace("return x", "if x == 0:\n        return 2\n    return x"))
        self.assertEqual(self.check(3)["status"], "unknown")

    def test_rule_weakening_under_same_id(self):
        self.bind()
        self.source.write_text(PROGRAM.replace("result == x", "result >= x"))
        self.assertTrue(self.check(4)["changes"]["amount.py"]["changed_rules"])

    def test_revision_and_mapping_are_pinned(self):
        self.bind()
        self.spec.write_text(self.spec.read_text() + "\nAC-3. More.")
        self.assertEqual(self.check(4)["status"], "stale")
        self.task["checks"][0]["id"] = "AC-2"
        self.save()
        self.assertEqual(self.check(4)["status"], "stale")
        self.assertEqual(self.call("bind", 2)["status"], "invalid")
        (self.root / "state.json").write_text("{}")
        self.assertIn("digest", self.check(4)["reason"])

    def test_missing_quote_ambiguous_goal_and_uncovered_requirement(self):
        self.spec.write_text("Keep the amount. Keep the amount.")
        self.call("bind", 2)
        self.spec.write_text("Keep the amount. Delivery is audited.")
        self.source.write_text('note = """' + PROGRAM + '"""')
        self.assertEqual(self.call("bind", 3)["status"], "unknown")
        self.source.write_text(PROGRAM)
        self.task["checks"].append(dict(id="AC-2", quote="Delivery is audited.", method="manual"))
        self.save()
        self.bind()
        self.assertEqual([r["status"] for r in self.check(3)["checks"]], ["observed", "unknown"])

    def test_duplicate_keys_empty_scope_commands_and_external_inputs(self):
        path = self.root / "task.json"
        path.write_text('{"version":1,"version":1}')
        self.assertIn("duplicate", self.call("bind", 2)["reason"])
        self.task["checks"][0]["command"] = "echo unexpected"
        self.save()
        self.call("bind", 2)
        self.task.update(checks=[])
        self.save()
        self.call("bind", 2)
        self.task.update(checks=[dict(id="AC", quote="X", method="manual")], spec="../story.md")
        self.save()
        self.call("bind", 2)

    def test_missing_pin_is_a_machine_readable_error(self):
        self.bind()
        self.assertEqual(self.call("check", 2)["status"], "invalid")

    def test_foreign_markdown_layouts(self):
        for path, text in [("specs/001-amount/spec.md", "## Requirements\n- **FR-001**: Keep the amount."),
                           ("changes/amount/specs/amount/spec.md",
                            "## ADDED Requirements\n### Requirement: Preserve\nThe system SHALL keep the amount.")]:
            with self.subTest(path=path):
                (self.root / path).parent.mkdir(parents=True)
                (self.root / path).write_text(text)
                self.task["spec"] = path
                self.task["checks"][0]["quote"] = text.splitlines()[-1]
                self.save()
                self.bind()
                result = self.check(0)
                self.assertEqual(result["checks"][0]["spec_line"], len(text.splitlines()))
                self.assertEqual(result["status"], "observed")
                (self.root / "state.json").unlink()

    def test_one_spec_ten_languages_and_a_single_regression(self):
        from tests import code_matrix

        checks = []
        for language, text in code_matrix.IDENTITY.items():
            path = code_matrix.filename(language, "amount")
            (self.root / path).write_text(text + "\n")
            checks.append(dict(id="AC-1/" + language, quote="Keep the amount.", source=path,
                               goal=code_matrix.GOAL, method="code"))
        self.task["checks"] = checks
        self.save()
        self.bind()
        self.assertEqual(len(self.check(0)["checks"]), 10)
        self.source.write_text(code_matrix.controls("python")["mutation"])
        results = self.check(1)["checks"]
        self.assertEqual([r["id"] for r in results if r["status"] != "observed"], ["AC-1/python"])

    def test_payment_go_goal(self):
        task = json.loads((ROOT / "examples/sdd/payment.json").read_text())
        for name in (task["spec"], task["checks"][0]["source"]):
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / name, self.root / name)
        self.task = task
        self.save()
        self.bind()
        row, = self.check(0)["checks"]
        self.assertEqual(row["id"], "PAY-1")
        self.assertEqual(row["evidence"]["goal"]["id"], "payment.accept/v1/returned")

    def test_samples_require_an_explicit_trusted_file_and_recompute(self):
        self.task = json.loads((ROOT / "examples/sdd/task.json").read_text())
        self.save()
        src = self.task["checks"][0]["source"]
        for name in (src, self.task["spec"]):
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / name, self.root / name)
        file = self.root / src
        original = file.read_text()
        self.bind()
        self.check(3)
        self.check(3, "--trust-sample", "amount.py")
        file.write_text(original.replace('if variant == "duplicate-event":', 'if True:'))
        broken = self.check(1, "--trust-sample", src)
        failure = broken["checks"][0]["evidence"]["first_failure"]
        self.assertEqual(failure["id"], "reserve/v1/INV-1")
        self.assertEqual(failure["observation"]["delta"], ["A"])
        file.write_text(original)
        self.assertEqual(self.check(0, "--trust-sample", src)["checks"][0]["evidence"]["failed_traces"], 0)
