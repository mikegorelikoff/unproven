"""Probe a saved comparison outside the project using the installed CLI."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


EXAMPLES = Path(__file__).resolve().parents[1] / "examples/reserve"
PY, TS, REQ = (EXAMPLES / name for name in ("reserve.py", "reserve.ts", "requirements.json"))
CLI = Path(sys.executable).with_name("contracts")
DUP, CONFLICT = "duplicate-event", "ignore-conflict"
INV, REQ2 = "reserve/v1/INV-1", "reserve/v1/REQ-2"
A1, A2 = dict(key="A", units=1), dict(key="A", units=2)


class Probe(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name)
        cls.reference = cls.root / "reference.py"
        cls.reference.write_bytes(PY.read_bytes())
        cls.saved = cls.root / "runs.json"
        raw = subprocess.run([CLI, "compare", cls.reference, "--requirements", REQ, "--python", PY,
                              "--typescript", TS, "--variant", "all"], cwd=cls.root,
                             timeout=30, capture_output=True)
        if raw.returncode != 3 or json.loads(raw.stdout)["status"] != "unknown":
            raise AssertionError("expected missing-journal in combined comparison")
        cls.original = raw.stdout
        cls.saved.write_bytes(raw.stdout)

    def write(self, name, data):
        path = self.root / name
        path.write_text(data if isinstance(data, str) else json.dumps(data))
        return path

    def cli(self, exit_code, *args, env=None):
        process = subprocess.run([CLI, *args], cwd=self.root, timeout=30, capture_output=True, env=env)
        self.assertEqual(process.stderr, b"")
        result = json.loads(process.stdout)
        self.assertEqual(process.returncode, exit_code, (result["status"], result.get("reason")))
        self.assertTrue(result["local"])
        if exit_code != 2:
            self.assertFalse(result["ci_eligible"] or result["code_checked"])
        return result

    def probe(self, exit_code, *extra, program=PY, language="python", variant=DUP, goal=INV,
              report=None, reference=None, requirements=REQ, env=None):
        return self.cli(exit_code, "probe", reference or self.reference, report or self.saved,
                        "--requirements", requirements, "--program", program, "--language", language,
                        "--variant", variant, "--goal", goal, *extra, env=env)

    def test_reproduce_then_repair_only_duplicate(self):
        for language, program, clause, repair in (
                ("python", PY, 'if variant == "duplicate-event":\n            state["events"].append(key)', ""),
                ("typescript", TS, "if (variant === 'duplicate-event') state.events.push(key)", "")):
            with self.subTest(language=language):
                result = self.probe(1, language=language, program=program)
                self.assertEqual(result["initial"], dict(stock=3, accepted={}, events=[]))
                self.assertEqual(result["steps"], [A1, A1])
                self.assertEqual(result["previous"]["status"], "unchanged")
                self.assertEqual(result["previous_run"], json.loads(self.original)["run"])
                self.assertTrue(result["reproduced"])
                self.assertNotEqual(result["original"]["run"], result["result"]["run"])
                for run in (result["original"], result["result"]):
                    first = run["first_failure"]
                    self.assertEqual((first["id"], first["cause"], first["step"]), (INV, DUP, 2))
                    self.assertEqual([r["actual"]["reply"] for r in run["records"]], ["reserved"] * 2)
                    step = run["records"][1]
                    self.assertEqual(step["observation"]["events_before"], ["A"])
                    self.assertEqual(step["observation"]["events"], ["A", "A"])
                    self.assertEqual(step["actual"]["after"], dict(stock=2, accepted={"A": 1}))
                    self.assertEqual((step["expected"]["delta"], step["actual"]["delta"]), ([], ["A"]))

                fixed = self.write("fixed" + program.suffix, program.read_text().replace(clause, repair))
                success = self.probe(0, program=fixed, language=language)
                self.assertEqual((success["status"], success["scope"]), ("satisfied", "saved-prefix"))
                self.assertFalse(success["reproduced"])
                self.assertEqual(success["previous"]["status"], "stale")
                self.assertTrue(success["previous"]["implementation_changed"])
                self.assertEqual(success["previous"]["changed_rules"], [])
                self.assertIn(REQ2, success["open_goals"])
                self.assertEqual(success["owner_decision"]["status"], "pending")
                self.assertEqual(success["result"]["records"][1]["observation"]["events"], ["A"])
                self.assertEqual(success["result"]["observed_steps"], 2)
                self.assertEqual(success["result"]["traces"], 1)
                self.assertEqual(success["original"], result["original"])
                self.assertEqual(success["reference"], result["reference"])
        self.assertEqual(self.saved.read_bytes(), self.original)
        programs = ("--python", self.root / "fixed.py", "--typescript", self.root / "fixed.ts")
        self.cli(4, "compare", self.reference, "--requirements", REQ, *programs, "--replay", self.saved)
        comparison = self.cli(1, "compare", self.reference, "--requirements", REQ, *programs,
                              "--variant", CONFLICT)
        for runs in comparison["results"].values():
            failure = runs[CONFLICT]["first_failure"]
            self.assertEqual((failure["id"], failure["steps"]), (REQ2, [A1, A2]))
            self.assertEqual((failure["expected"], failure["observed"]), ("conflict", "reserved"))

    def test_local_repair_leaves_real_conflicts_in_both_control_programs(self):
        # Both faults coexist in the same version, without switching the
        # adapter to a different variant between the probe and the full run.
        programs = {
            "python": (PY, 'return "reserved" if variant == "ignore-conflict" else "conflict"',
                       'return "reserved"', 'if variant == "duplicate-event":', 'if True:'),
            "typescript": (TS, "else if (variant !== 'ignore-conflict')", "else if (false)",
                           "if (variant === 'duplicate-event')", "if (true)"),
        }
        sources = {}
        repairs = {}
        for language, (base, conflict, bypass, duplicate, always) in programs.items():
            repairs[language] = base.read_text().replace(conflict, bypass)
            sources[language] = self.write("candidate" + base.suffix,
                                           repairs[language].replace(duplicate, always))

        args = ("compare", self.reference, "--requirements", REQ,
                "--python", sources["python"], "--typescript", sources["typescript"])
        before = self.cli(1, *args)
        report = self.write("two-defects.json", before)
        for language, path in sources.items():
            self.assertEqual(before["results"][language]["control"]["failed_traces"], 162)
            path.write_text(repairs[language])
            selection = dict(language=language, program=path, report=report, variant="control")
            fixed = self.probe(0, **selection)
            self.assertEqual(fixed["steps"], [A1, A1])
            self.assertIn(REQ2, fixed["open_goals"])
            conflict = self.probe(1, goal=REQ2, **selection)
            self.assertEqual(conflict["steps"], [A1, A2])
            self.assertTrue(conflict["reproduced"])

        after = self.cli(1, *args, "--previous", report)
        self.assertEqual(after["previous"]["status"], "stale")
        for language in sources:
            result = after["results"][language]["control"]
            self.assertEqual((result["traces"], result["failed_traces"]), (258, 116))
            self.assertEqual({failure["id"] for failure in result["failures"]}, {REQ2})
        self.assertEqual(json.loads(report.read_bytes()), before)

    def test_rule_only_edit_does_not_relax_reference(self):
        code = PY.read_text().replace("new.Units == old.Units && effects.Count == 0",
                                      "new.Units == old.Units && effects.Count >= 0", 1)
        result = self.probe(1, program=self.write("weak.py", code))
        self.assertEqual(result["previous"]["status"], "stale")
        self.assertEqual(result["previous"]["changed_rules"], [INV])
        self.assertFalse(result["previous"]["implementation_changed"])
        self.assertTrue(result["reproduced"])
        self.assertEqual(result["result"]["first_failure"]["expected"], [])

    def test_unavailable_or_different_failure_is_never_a_fix_or_reproduction(self):
        code = PY.read_text()
        lost = code.replace('if trace["variant"] != "missing-journal":', "if step == 1:")
        result = self.probe(3, program=self.write("lost.py", lost))
        self.assertIn("journal", result["reason"])
        self.assertFalse(result["reproduced"])
        self.assertIn(INV, result["open_goals"])
        broken = code.replace('observation["events_before"] = before', 'observation["events_before"] = []')
        result = self.probe(3, program=self.write("broken.py", broken))
        self.assertIn("journal before", result["reason"])
        self.assertFalse(result["reproduced"])
        for new, step, rule in (
                (code.replace('append(key)', 'append("B")', 1), 2, INV),
                (code.replace('state["stock"] -= units', "pass"), 1, "reserve/v1/REQ-1")):
            result = self.probe(1, program=self.write("other.py", new))
            first = result["result"]["first_failure"]
            self.assertEqual((first["step"], first["id"]), (step, rule))
            self.assertNotEqual(first["cause"], DUP)
            self.assertFalse(result["reproduced"])
            self.assertIn(INV, result["open_goals"])

    def test_goal_selection_is_not_limited_to_first_failed_goal(self):
        both = self.write("both.py", PY.read_text().replace('return "insufficient"', 'return "reserved"'))
        saved = self.cli(1, "compare", self.reference, "--requirements", REQ, "--python", both,
                         "--typescript", TS, "--variant", DUP)
        self.assertEqual(saved["results"]["python"][DUP]["first_failure"]["step"], 1)
        chosen = self.probe(1, program=both, report=self.write("two.json", saved))
        self.assertTrue(chosen["reproduced"])
        self.assertEqual(chosen["steps"], [A1, A1])
        self.assertEqual(chosen["original"]["first_failure"]["trace"], 7)
        self.assertEqual(len(chosen["original"]["records"]), 2)

    def test_unrelated_gap_and_manual_requirement_remain_open(self):
        gap = self.write("gap.py", "\n".join(l for l in PY.read_text().splitlines() if "@case REQ-3" not in l))
        data = json.loads(REQ.read_text())
        data["requirements"].append(dict(id="MANUAL", revision=1, owner="reviewer", text="Review wording."))
        req = self.write("manual.json", data)
        saved = self.cli(3, "compare", gap, "--requirements", req, "--python", PY, "--typescript", TS,
                         "--variant", DUP)
        report = self.write("gap.json", saved)
        fixed = self.write("correct.py", PY.read_text().replace('if variant == "duplicate-event":', "if False:"))
        for program, exit_code in ((PY, 1), (fixed, 0)):
            result = self.probe(exit_code, program=program, report=report, reference=gap, requirements=req)
            self.assertEqual(result["reproduced"], program == PY)
            self.assertIn("reserve/v1/REQ-3", result["open_goals"])
            self.assertIn("reserve/v1/MANUAL", result["open_goals"])
            self.assertEqual(result["reference_status"], "unknown")
            self.assertIn("no matching", result["reference_reason"])

    def test_changed_branch_at_the_same_token_marks_probe_and_comparison_stale(self):
        def source(prefix):
            return PY.read_text().replace('    return "reserved"\n',
                                          prefix + '# @assert seen: true\n    return "reserved"\n')
        before = self.write("outer.py", source("    "))
        compare = ["compare", self.reference, "--requirements", REQ, "--variant", DUP, "--typescript", TS]
        saved = self.write("outer.json", self.cli(1, *compare, "--python", before))
        after = self.write("inner.py", source("        "))
        probe = self.probe(1, program=after, report=saved)["previous"]
        result = self.cli(1, *compare, "--python", after, "--previous", saved)["previous"]
        self.assertEqual(probe["status"], "stale")
        self.assertEqual(result["status"], "stale")
        for change in (probe, result["programs"]["python"]):
            self.assertEqual(change["changed_rules"], ["reserve/v1/seen"])
            self.assertFalse(change["implementation_changed"])

    def test_verifier_revision_does_not_change_the_same_source(self):
        from contracts.compare import program_changes
        prior = json.loads(self.original)["inputs"]["programs"]["python"]
        name = "reserve/v1/seen"
        old = dict(prior, verifier="old", rules={**prior["rules"], name: "old-format"})
        new = dict(prior, verifier="new", rules={**prior["rules"], name: "new-format"})
        self.assertEqual(program_changes(old, new)["changed_rules"], [])
        self.assertEqual(program_changes(old, dict(new, source="changed"))["changed_rules"], [name])

    def test_changed_source_and_legacy_point_keep_other_edits_visible(self):
        from contracts.compare import program_changes
        prior = json.loads(self.original)["inputs"]["programs"]["python"]
        name, other = "reserve/v1/seen", "reserve/v1/other"
        old = dict(prior, rules={**prior["rules"], name: "offset"})
        old.pop("checkpoint_slots", None)
        new = dict(prior, rules={**prior["rules"], name: "path", other: "weaker"},
                   source="changed", checkpoint_slots=[name])
        delta = program_changes(old, new)
        self.assertEqual(delta["changed_rules"], [other])
        self.assertEqual(delta["rule_comparison"]["status"], "unknown")
        self.assertEqual(delta["rule_comparison"]["rules"], [name])

    def test_moved_assertion_and_environment_change(self):
        line = '        state["stock"] -= units\n'
        point = '        # @assert seen: true\n'
        before = self.write("before.py", PY.read_text().replace(line, point + line))
        after = self.write("after.py", PY.read_text().replace(line, line + point))
        saved = self.cli(1, "compare", self.reference, "--requirements", REQ, "--python", before,
                         "--typescript", TS, "--variant", DUP)
        probe = self.probe(1, program=after, report=self.write("point.json", saved))
        self.assertEqual(probe["previous"]["changed_rules"], ["reserve/v1/seen"])
        self.assertFalse(probe["previous"]["implementation_changed"])
        env = dict(os.environ, PATH=os.environ["PATH"] + ":/tmp/none")
        probe = self.probe(1, env=env)
        self.assertEqual(probe["previous"]["status"], "stale")
        self.assertNotEqual(probe["environment"], probe["previous"]["environment"])
        self.assertTrue(probe["timestamp"] and probe["assumptions"])
        self.assertEqual(probe["protocol"], 1)

    def test_reject_empty_or_changed_input_before_execution(self):
        marker = self.root / "called"
        watch = self.write("watch.py", f"open({str(marker)!r}, 'w').close()\n" + PY.read_text())
        for selection in (dict(goal="INV-1"), dict(goal="reserve/v1/missing"), dict(goal=REQ2),
                          dict(variant="control"), dict(variant="all"), dict(language="typescript")):
            self.assertTrue(self.probe(2, program=watch, **selection)["reason"])
        self.probe(2, "--goal", INV, program=watch)
        self.probe(4, program=watch, reference=self.write("new.py", PY.read_text() + "\n"))
        self.probe(4, program=watch, requirements=self.write("new.json", REQ.read_text() + "\n"))
        for corrupt in (lambda run: run["reproducer"]["steps"].pop(),
                        lambda run: run["first_failure"].update(cause="forged"),
                        lambda run: run["records"][7]["action"].update(units=True),
                        lambda run: run["failures"][0]["steps"].pop()):
            saved = json.loads(self.original)
            corrupt(saved["results"]["python"][DUP])
            self.probe(4, program=watch, report=self.write("changed.json", saved))
        saved = json.loads(self.original)
        saved["reference"]["table"][0]["reply"] = "conflict"
        self.probe(4, program=watch, report=self.write("changed.json", saved))
        saved = json.loads(self.original)
        del saved["run"]
        self.probe(2, program=watch, report=self.write("deleted.json", saved))
        self.assertFalse(marker.exists())

    def test_report_paths_are_inert_and_diagnostics_are_data(self):
        marker = self.root / "unexpected"
        saved = json.loads(self.original)
        saved["files"]["python"] = str(self.write("sentinel.py",
            f"open({str(marker)!r}, 'w').close()\n" + PY.read_text()))
        text = f"""'quoted' "$(touch {marker})" """
        code = PY.read_text().replace("    main()", f"    sys.exit({text!r})")
        result = self.probe(3, program=self.write("exit.py", code), report=self.write("paths.json", saved))
        self.assertIn(text.strip(), result["reason"])
        self.assertFalse(marker.exists())
