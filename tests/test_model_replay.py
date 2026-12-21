import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from contracts import cli, model_replay
from model_replay_matrix import PY, SAMPLES, TABLE, verify


class Replay(unittest.TestCase):
    def setUp(self):
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)

    def test_real_matrix(self):
        self.assertEqual(len(verify(self.root)["cases"]), 9)

    def call(self, table=TABLE, python=SAMPLES / "reserve.py", extra=()):
        args = cli.arguments(["model-replay", str(table), "--python", str(python),
                              "--typescript", str(SAMPLES / "reserve.ts"), *extra])
        return cli.dispatch(args)

    def test_refuse_unconfirmed_trace(self):
        file = self.root / "table.json"
        data = json.loads(TABLE.read_bytes())
        data["transitions"].pop()
        file.write_text(json.dumps(data))
        with patch.object(model_replay, "run_sample", side_effect=AssertionError):
            for result in (self.call(table=file), self.call(extra=["--assumptions", str(file)])):
                self.assertEqual(result["status"], "unknown")
                self.assertFalse(result["executed"])

    def test_method_scope_and_input_drift(self):
        original = model_replay._application
        for key in ("method", "scope", "trace_id", "subject"):
            def edited(*args):
                run = original(*args)
                if run["subject"] == "python":
                    run[key] = "other"
                return run
            with patch.object(model_replay, "_application", edited):
                result = self.call()
                self.assertEqual(result["pairs"]["python"]["status"], "unknown")
                self.assertEqual(result["score"]["matched"], 2)

    def test_changed_program_is_not_one_pair(self):
        program = self.root / "reserve.py"
        program.write_text(PY)
        original = model_replay.run_sample

        def drift(*args):
            result = original(*args)
            program.write_text(PY + "\n")
            return result
        with patch.object(model_replay, "run_sample", drift):
            result = self.call(python=program)
            self.assertEqual(result["pairs"]["python"]["status"], "stale")
            self.assertEqual(result["score"]["matched"], 2)

    def test_weaker_comment_changes_rules_not_reference(self):
        program = self.root / "reserve.py"
        program.write_text(PY.replace("effects.Count == 0", "effects.Count >= 0"))
        before = self.call()["pairs"]["python"]["runs"][0]
        after = self.call(python=program)["pairs"]["python"]["runs"][0]
        self.assertNotEqual(before["inputs"]["rules"], after["inputs"]["rules"])
        self.assertEqual(before["inputs"]["implementation"], after["inputs"]["implementation"])
        self.assertEqual(before["result"]["reference"], after["result"]["reference"])
        program.write_text(PY.replace("def reserve(", "def missing("))
        self.assertEqual(self.call(python=program)["pairs"]["python"]["status"], "unknown")

    def test_story_is_bound_to_trace(self):
        changed = self.root / "story.md"
        changed.write_bytes(model_replay.REPLAY_STORY.read_bytes() + b"\\n")
        original = self.call()
        self.assertIn("trusted local adapters", original["assumptions"])
        with patch.object(model_replay, "REPLAY_STORY", changed):
            self.assertNotEqual(self.call()["trace_id"], original["trace_id"])

    def test_partial_graph_retains_independent_witness(self):
        data = json.loads(TABLE.read_bytes())
        data["transitions"].pop()
        next(r for r in data["transitions"] if r["before"] == [1, 0] and r["rule"] == "INV-1")["emitted"] = ["A"]
        table = self.root / "partial.json"
        table.write_text(json.dumps(data))
        result = self.call(table)
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["trace"], ["A1", "A1"])
        self.assertEqual(result["score"]["matched"], 2)

    def test_other_key_is_a_shared_obligation(self):
        data = json.loads(TABLE.read_bytes())
        next(r for r in data["transitions"] if r["before"] == [1, 0] and
             r["action"] == dict(key="B", units=1))["reply"] = "conflict"
        table = self.root / "changed.json"
        table.write_text(json.dumps(data))
        py = self.root / "reserve.py"
        py.write_text(PY.replace('state["stock"] -= units', 'state["accepted"].clear()\n        state["stock"] -= units'))
        result = self.call(table, py)
        self.assertEqual(result["trace"], ["A1", "B1"])
        self.assertEqual(result["pairs"]["python"]["runs"][0]["result"]["first_failure"]["id"], "reserve/v1/other")

    def test_late_program_drift_and_invalid_reparse(self):
        py = self.root / "reserve.py"
        original = model_replay.run_sample
        for turn, content in ((4, PY + "\n"), (1, "not valid code !")):
            py.write_text(PY)
            count = 0

            def change(*args):
                nonlocal count
                result = original(*args)
                count += 1
                if count == turn:
                    py.write_text(content)
                return result
            with self.subTest(turn=turn), patch.object(model_replay, "run_sample", change):
                result = self.call(python=py)
                self.assertEqual(result["pairs"]["python"]["status"], "stale")
                self.assertEqual(result["pairs"]["typescript"]["status"], "satisfied")

    def test_no_before_snapshot_no_credit(self):
        py = self.root / "reserve.py"
        py.write_text(PY.replace('            emit(**observation)',
                                 '            if step == 4: del observation["events_before"]\n            emit(**observation)'))
        result = self.call(python=py)
        self.assertEqual(result["pairs"]["python"]["status"], "unknown")
        self.assertEqual(result["score"]["matched"], 2)
