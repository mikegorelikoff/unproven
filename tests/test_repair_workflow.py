"""Cross the local probe / independent build boundary using one candidate directory."""
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
CLI = Path(sys.executable).with_name("contracts")


class RepairWorkflow(unittest.TestCase):
    def test_passing_probe_does_not_hide_unrelated_conflict(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            baseline = shutil.copytree(EXAMPLES / "acceptance", root / "plan")
            build = root / "build"
            build.mkdir()
            for name in ("reserve.py", "reserve.ts", "requirements.json"):
                shutil.copyfile(EXAMPLES / "reserve" / name, build / name)
            reference = baseline / "reserve.py"
            req = baseline / "requirements.json"
            plan = baseline / "plan.json"
            program = build / "reserve.py"
            original = program.read_text()
            untouched = {p: p.read_bytes() for p in baseline.iterdir() if p.is_file()}

            def execute(code, *command):
                proc = subprocess.run([CLI, *command], cwd=root, capture_output=True, timeout=90)
                self.assertEqual(proc.stderr, b"")
                result = json.loads(proc.stdout)
                self.assertEqual(proc.returncode, code, result.get("reason"))
                self.assertTrue(result["local"])
                self.assertFalse(result["ci_eligible"])
                return result

            # Two independent regressions in the ordinary control path.
            partial = original.replace('return "reserved" if variant == "ignore-conflict" else "conflict"',
                                       'return "reserved"')
            program.write_text(partial.replace('if variant == "duplicate-event":', 'if True:'))
            first = execute(1, "compare", reference, "--requirements", req,
                            "--python", program, "--typescript", build / "reserve.ts")
            self.assertEqual(first["results"]["python"]["control"]["failed_traces"], 162)
            saved = root / "first.json"
            saved.write_text(json.dumps(first))

            program.write_text(partial)
            probe = execute(0, "probe", reference, saved, "--requirements", req, "--language", "python",
                            "--variant", "control", "--goal", "reserve/v1/INV-1", "--program", program)
            self.assertEqual(probe["status"], "satisfied")
            self.assertIn("reserve/v1/REQ-2", probe["open_goals"])
            digest = sha256(program.read_bytes()).hexdigest()
            self.assertEqual(probe["program"]["source"], digest)
            failed = execute(1, "accept", plan, build, "--cost-micros", "0")
            self.assertEqual(failed["inputs"]["files"]["reserve.py"], digest)
            self.assertEqual(failed["reference"], probe["reference"])
            self.assertFalse(failed["experiment_passed"])
            for attempt in failed["runs"]:
                control = attempt["samples"]["python"]["control"]["summary"]
                self.assertEqual(control["failed_traces"], 116)
                self.assertEqual(control["first_failure"]["id"], "reserve/v1/REQ-2")

            program.write_text(original)
            saved.write_text(json.dumps(failed))
            stale = execute(4, "accept", plan, build, "--check", saved)
            self.assertEqual(stale["status"], "stale")
            passed = execute(0, "accept", plan, build, "--cost-micros", "0")
            self.assertEqual(passed["score"], {"matched": 16, "total": 16})
            self.assertTrue(passed["experiment_passed"])
            self.assertNotEqual(passed["inputs"]["build"], failed["inputs"]["build"])
            self.assertEqual(passed["reference"], probe["reference"])
            self.assertEqual(untouched, {p: p.read_bytes() for p in baseline.iterdir() if p.is_file()})
