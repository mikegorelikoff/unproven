"""Independent review of revision changes through installed commands."""
from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from contracts.impact_graph import affected

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
CLI = Path(sys.executable).with_name("contracts")


class Impact(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.v1 = shutil.copytree(EXAMPLES / "acceptance", self.root / "old")
        self.v2 = shutil.copytree(EXAMPLES / "change", self.root / "new")
        self.old = Path(shutil.copyfile(self.v1 / "reserve.py", self.root / "old.py"))
        self.new = Path(shutil.copyfile(self.v2 / "reserve.py", self.root / "new.py"))
        self.previous = self.root / "previous.json"

    def call(self, folder, program, *args, code=0):
        proc = subprocess.run([CLI, "impact", folder / "plan.json", program, *args],
                              cwd=self.root, timeout=30, capture_output=True)
        self.assertEqual(proc.stderr, b"")
        result = json.loads(proc.stdout)
        self.assertEqual(proc.returncode, code, result.get("reason"))
        self.assertTrue(result["local"])
        self.assertFalse(result.get("ci_eligible") or result.get("code_checked") or result.get("decision_reused"))
        if code != 2:
            self.assertEqual(result["owner_decision"]["status"], "pending")
        return result

    def baseline(self):
        result = self.call(self.v1, self.old)
        self.previous.write_text(json.dumps(result))
        return result

    def test_change_with_two_real_runs_each_and_distinct_refusal_state(self):
        old = self.baseline()
        original = self.previous.read_bytes()
        new = self.call(self.v2, self.new, "--previous", self.previous, code=4)
        self.assertEqual(self.previous.read_bytes(), original)
        self.assertEqual(new["current_status"], "unknown")
        self.assertEqual(new["previous"]["revision"], old["revision"])
        self.assertNotEqual(old["revision"], new["revision"])
        self.assertEqual(len({run["run"] for r in (old, new) for run in r["runs"]}), 4)
        for report, count in ((old, 4), (new, 3)):
            score = report["repeatability"]
            self.assertEqual((score["matched"], score["total"]), (count, 4))
            self.assertEqual((score["language"], score["method"]), ("python", "bounded-samples"))
            for run in report["runs"]:
                self.assertEqual(run["revision"], report["revision"])
                self.assertEqual(run["records"]["A4,A1"]["status"], "satisfied")
        examples = new["previous"]["examples"]
        self.assertEqual([r["reply"] for r in examples["A4,A1"]["before"]], ["insufficient", "reserved"])
        reject, conflict = examples["A4,A1"]["after"]
        self.assertEqual(reject["after"], {"stock": 3, "accepted": {}, "rejected": {"A": 4}})
        self.assertEqual(conflict["before"], reject["after"])
        self.assertEqual((conflict["reply"], conflict["delta"]), ("conflict", []))
        self.assertEqual(examples["A4,A4"]["before"][1]["reply"], "insufficient")
        gap = examples["A4,A4"]["after"][1]
        self.assertEqual(gap["status"], "unknown")
        self.assertNotIn("reply", gap)
        self.assertTrue(gap["reason"])
        path = ["requirement:REQ-3", "clause:REQ-3", "expected:A4,A1", "sample:A4,A1"]
        self.assertIn(path, new["previous"]["stale"]["sample:A4,A1"]["paths"])
        self.assertIn("clause:other", new["previous"]["independent_local_only"])
        self.assertEqual(new["code"]["status"], "unknown")
        self.assertTrue(any(op["path"] and op["source"] == "return None" for op in new["code"]["operations"]))

    def test_one_input_changes_all_its_dependents_and_only_its_dependents(self):
        manifest = self.baseline()["manifest"]
        cases = ("A4,A1", "A4,A4", "A1,A1", "A1,A2")
        names = ("initial", "other", "REQ-1", "REQ-2", "REQ-3", "INV-1")
        samples = {"sample:" + c for c in cases}
        examples = {"expected:" + c for c in cases}
        goals = {"goal:" + n for n in names}
        clauses = {"clause:" + n for n in names}
        model = {"model", "review"}
        execution = {"execution", "review"} | samples
        code = {"code", "review"}
        all_records = model | execution | code | clauses | goals | examples
        expectations = {
            "requirement:REQ-3": model | {"clause:REQ-3", "expected:A4,A1", "expected:A4,A4",
                                          "sample:A4,A1", "sample:A4,A4"},
            "profile": all_records - clauses,
            "table": model | samples,
            "interpreter": all_records - {"execution"},
            "policy": {"review"} | samples,
            "artifact": code | execution,
            "adapter": execution, "observer": execution, "environment": execution,
            "assumptions": execution | goals | code,
            "corpus": execution | model | examples,
            "rule:REQ-3": {"clause:REQ-3"} | model | examples | samples,
            "translator": code | goals, "operation-model": code,
            "links": model | samples, "contract": all_records - clauses,
            "verifier": {"review"},
        }
        for key, expected in expectations.items():
            with self.subTest(key=key):
                changed = deepcopy(manifest)
                changed["inputs"][key] = "changed"
                result = affected(manifest, changed)
                self.assertEqual(result["changed_inputs"], [key])
                self.assertEqual(set(result["stale"]), expected)
                self.assertEqual(set(result["independent_local_only"]), all_records - expected)
                self.assertIn("review", result["stale"])
                for record, entry in result["stale"].items():
                    path, = entry["paths"]
                    self.assertEqual((path[0], path[-1]), (key, record))
                    for dependency, consumer in zip(path, path[1:]):
                        self.assertIn(dependency, manifest["dependencies"][consumer])
        changed = deepcopy(manifest)
        changed["dependencies"]["clause:REQ-3"].remove("requirement:REQ-3")
        result = affected(manifest, changed)
        self.assertIn("sample:A4,A1", result["stale"])
        self.assertIn("sample:A1,A1", result["independent_local_only"])

    def test_missing_inventory_or_link_forces_rerun(self):
        self.baseline()
        path = self.v1 / "dependencies.json"
        saved = json.loads(path.read_bytes())
        for field, scope in (("links", "operation"), ("operations", "suite"), ("file", "suite")):
            edited = deepcopy(saved)
            if field == "file":
                path.unlink()
            else:
                if field == "links":
                    del edited[field]["REQ-3"]
                else:
                    del edited[field]
                path.write_text(json.dumps(edited))
            result = self.call(self.v1, self.old, "--previous", self.previous, code=4)
            self.assertEqual(result["rerun"]["scope"], scope)
            self.assertEqual(result["previous"]["independent_local_only"], [])
            self.assertEqual(result["previous"]["stale"]["sample:A4,A1"]["status"], "stale")
            self.assertEqual(result["current_status"], "unknown")

    def test_body_rule_binding_and_unsupported_paths_are_distinct(self):
        raw = self.old.read_text()
        self.baseline()
        self.old.write_text(raw.replace('state["stock"] -= units', 'state["stock"] -= units + 1'))
        changed = self.call(self.v1, self.old, "--previous", self.previous, code=4)
        self.assertTrue(changed["previous"]["implementation_changed"])
        self.assertFalse(changed["previous"]["changed_rules"])
        self.assertIn("code", changed["previous"]["stale"])
        self.assertTrue(any(op["source"].endswith("units + 1") for op in changed["code"]["operations"]))
        self.assertLess(changed["repeatability"]["matched"], 4)
        for rule in ("# @ensures other: new.Other >= old.Other", "# @requires other: new.Other == old.Other"):
            self.old.write_text(raw.replace("# @ensures other: new.Other == old.Other", rule))
            prior = self.call(self.v1, self.old, "--previous", self.previous, code=4)["previous"]
            self.assertFalse(prior["implementation_changed"])
            self.assertEqual(prior["changed_rules"], ["other"])
        marker = "    # @assert count: point.Count >= 0\n"
        self.old.write_text(raw.replace("    if key in", marker + "    if key in", 1))
        marked = self.call(self.v1, self.old, code=3)
        self.assertIn("annotations", marked["manifest"]["review_issue"])
        self.previous.write_text(json.dumps(marked))
        self.old.write_text(raw.replace('    return "reserved"\n', marker + '    return "reserved"\n', 1))
        moved = self.call(self.v1, self.old, "--previous", self.previous, code=4)
        self.assertEqual(moved["previous"]["changed_rules"], ["count"])
        self.assertFalse(moved["previous"]["implementation_changed"])
        self.old.write_text(raw.replace('    if key in state["accepted"]:', '    while True:\n        break\n'
                                        '    if key in state["accepted"]:'))
        self.assertEqual(self.call(self.v1, self.old)["code"]["status"], "unknown")

    def test_restoring_text_under_new_revision_never_restores_decision(self):
        prior = self.baseline()
        req = self.v1 / "requirements.json"
        data = json.loads(req.read_bytes())
        data["requirements"][1]["revision"] += 1
        req.write_text(json.dumps(data))
        edited = self.call(self.v1, self.old, "--previous", self.previous, code=4)
        self.assertNotEqual(edited["revision"], prior["revision"])
        self.assertIn("requirement:REQ-3", edited["previous"]["changed_inputs"])
        self.assertIn("review", edited["previous"]["stale"])
        self.assertIn("sample:A1,A1", edited["previous"]["independent_local_only"])
        self.assertIn("sample:A4,A1", edited["previous"]["stale"])
        self.assertEqual(edited["current_status"], "unknown")
        self.assertFalse(edited["previous"]["implementation_changed"])

    def test_mixed_copied_missing_wrong_scope_or_wrong_measurement(self):
        old = self.baseline()
        new = self.call(self.v2, self.new, code=3)
        file = self.root / "audit.json"
        for edit, credit, code in (("mixed", 0, 4), ("copied", 0, 3), ("missing", 3, 3),
                                   ("method", 3, 3), ("scope", 3, 3), ("observation", 3, 3), ("none", 4, 0)):
            with self.subTest(edit=edit):
                report = deepcopy(old)
                first, second = report["runs"]
                if edit == "mixed":
                    report["runs"][1] = new["runs"][1]
                if edit == "copied":
                    report["runs"][1] = first
                if edit == "missing":
                    del second["records"]["A4,A1"]
                if edit in ("method", "scope"):
                    second["records"]["A4,A1"][edit] = "wrong"
                if edit == "observation":
                    second["wire"] = second["wire"].replace('"insufficient"', '"reserved"', 1)
                file.write_text(json.dumps(report))
                audited = self.call(self.v1, self.old, "--check", file, code=code)
                score = audited["repeatability"]
                self.assertEqual((score["matched"], score["total"]), (credit, 4))
        self.assertEqual(self.call(self.v2, self.new, "--check", self.previous, code=4)
                         ["repeatability"]["matched"], 0)

    def test_acceptance_rejects_one_run_of_another_build(self):
        build = self.root / "build"
        build.mkdir()
        for name in ("reserve.py", "reserve.ts", "requirements.json"):
            shutil.copyfile(self.v1 / name, build / name)
        cmd = [CLI, "accept", self.v1 / "plan.json", build]
        def fresh():
            return json.loads(subprocess.check_output([*cmd, "--cost-micros", "0"], cwd=self.root))
        old = fresh()
        p = build / "reserve.py"
        p.write_text(p.read_text().replace('if variant == "duplicate-event":', 'if False:'))
        new = fresh()
        combined = deepcopy(old)
        for field in ("records", "samples"):
            combined["runs"][1][field] = new["runs"][1][field]
        old["runs"][1] = new["runs"][1]
        p.write_bytes(self.old.read_bytes())
        # Replacing the sample run, wire and its derived records without the
        # summary must not make a transplanted transcript count as current.
        hybrid = deepcopy(combined)
        original = fresh()
        for language, variants in hybrid["runs"][1]["samples"].items():
            for kind, sample in variants.items():
                sample["summary"] = original["runs"][1]["samples"][language][kind]["summary"]
        for pair, incoming in zip(hybrid["pairs"], new["pairs"], strict=True):
            pair["outcomes"][1] = incoming["outcomes"][1]
        for archive in (old, combined, hybrid):
            self.previous.write_text(json.dumps(archive))
            result = subprocess.run([*cmd, "--check", self.previous], cwd=self.root, capture_output=True)
            self.assertEqual(result.returncode, 4)
            self.assertEqual(json.loads(result.stdout)["score"], {"matched": 0, "total": 16})

    def test_program_goal_moves_and_invalid_dependencies(self):
        raw = self.old.read_text().replace("@ensures other:", "@ensures other <- count:")
        marker = "    # @assert count: point.Count >= 0\n"
        self.old.write_text(raw.replace("    if key in", marker + "    if key in", 1))
        first = self.call(self.v1, self.old, code=3)
        self.previous.write_text(json.dumps(first))
        self.old.write_text(raw.replace('    return "reserved"\n', marker + '    return "reserved"\n'))
        prior = self.call(self.v1, self.old, "--previous", self.previous, code=4)["previous"]
        binding = prior["program_rules"]["count"]
        self.assertEqual(binding["before"]["kind"], "assert")
        self.assertNotEqual(binding["before"]["point"], binding["after"]["point"])
        self.assertIn(["annotation:count", "goal:count", "goal:other"], prior["stale"]["goal:other"]["paths"])
        self.assertIn("clause:other", prior["independent_local_only"])
        self.old.write_text(raw)
        self.assertEqual(self.call(self.v1, self.old, code=2)["rerun"]["scope"], "operation")
        for missing, expected in ((False, "operation"), (True, "suite")):
            if missing:
                (self.v1 / "dependencies.json").unlink()
            result = self.call(self.v1, self.old, "--previous", self.previous, code=4)
            self.assertEqual(result["rerun"]["scope"], expected)
            self.assertFalse(result["previous"]["independent_local_only"])

    def test_partial_run_keeps_counterexample_without_credit_or_stderr_verdict(self):
        raw = self.old.read_text()
        for error in ('raise RuntimeError("different revision")', 'sys.exit("violated")'):
            self.old.write_text(raw + "\n" + error + "\n")
            result = self.call(self.v1, self.old, code=3)
            self.assertEqual(result["repeatability"]["matched"], 0)
        bad = raw.replace('state["stock"] -= units', 'state["stock"] -= units + 1')
        for end in ('raise RuntimeError("late")', 'print("bad")'):
            self.old.write_text(bad.replace('emit(type="close", run=run, ok=True)', end))
            result = self.call(self.v1, self.old, code=3)
            self.assertEqual(result["repeatability"]["matched"], 0)
            for run in result["runs"]:
                step = run["records"]["A4,A1"]["steps"][1]
                self.assertEqual(step["status"], "violated")
                self.assertEqual(step["observed"]["new.Stock"], 1)
                self.assertEqual(step["expected"]["new.Stock"], 2)
            self.previous.write_text(json.dumps(result))
            audit = self.call(self.v1, self.old, "--check", self.previous, code=3)
            self.assertEqual(audit["repeatability"], result["repeatability"])

    def test_extra_pair_and_changed_observer_cannot_inflate_score(self):
        plan = self.v2 / "plan.json"
        data = json.loads(plan.read_bytes())
        data["coverage"]["traces"].append("A2,A2")
        plan.write_text(json.dumps(data))
        score = self.call(self.v2, self.new, code=3)["repeatability"]
        self.assertEqual((score["matched"], score["total"]), (3, 5))
        self.assertEqual(score["pairs"]["A2,A2"]["outcomes"], [None, None])
        self.old.write_text(self.old.read_text().replace("def emit(**data):", "def emit(**data):\n    pass"))
        score = self.call(self.v1, self.old, code=3)["repeatability"]
        self.assertEqual((score["matched"], score["total"]), (0, 4))

    def test_recompute_inputs_from_separate_verifier_and_plan_copies(self):
        # Run copies with normal imports to exercise the real input hashing boundary.
        pkg = shutil.copytree(EXAMPLES.parent / "src/contracts", self.root / "contracts",
                              ignore=shutil.ignore_patterns("__pycache__"))
        first = self.baseline()
        plan = self.v1 / "plan.json"
        def changed(key, wanted, *, env=None):
            proc = subprocess.run([sys.executable, "-B", "-m", "contracts", "impact", plan, self.old,
                                   "--previous", self.previous], cwd=self.root, env=env, capture_output=True)
            self.assertEqual(proc.returncode, 4, proc.stderr)
            report = json.loads(proc.stdout)
            self.assertNotEqual(first["manifest"]["inputs"][key], report["manifest"]["inputs"][key])
            previous = report["previous"]
            for record in wanted:
                self.assertIn(record, previous["stale"], (key, record))
                self.assertTrue(any(path[0] == key for path in previous["stale"][record]["paths"]),
                                (key, record))
            self.assertIn("review", previous["stale"])
        for module, key, expected in (
                ("predicate", "interpreter", ("clause:REQ-3", "expected:A4,A1", "sample:A4,A1")),
                ("protocol", "adapter", ("execution", "sample:A4,A1")),
                ("code_ir", "translator", ("code", "goal:other")),
                ("impact", "verifier", ("review",))):
            file = pkg / (module + ".py")
            data = file.read_bytes()
            file.write_bytes(data + b"\n# changed version\n")
            changed(key, expected)
            file.write_bytes(data)
        original = plan.read_bytes()
        for key in ("profile", "policy", "assumptions", "corpus"):
            data = json.loads(original)
            if key == "policy":
                data["require_manual"] = True
            elif key == "assumptions":
                data[key].append("new premise")
            else:
                data["coverage"][key] = "changed"
            plan.write_text(json.dumps(data))
            changed(key, ("sample:A1,A1", "sample:A4,A1"))
            plan.write_bytes(original)
        changed("environment", ("execution", "sample:A4,A4"), env=dict(os.environ, PATH=str(self.root)))
        self.old.write_text(self.old.read_text().replace(" -= units", " -= units + 1"))
        changed("operation-model", ("code",))
        ref = self.v1 / "reserve.py"
        ref.write_text(ref.read_text().replace("new.Stock == old.Stock - req.Units",
                                               "new.Stock == old.Stock - req.Units - 1"))
        changed("table", ("model", "sample:A1,A1"))

    def test_restoring_link_only_disqualifies_previous_observations(self):
        path = self.v1 / "dependencies.json"
        initial = path.read_bytes()
        inventory = json.loads(initial)
        del inventory["links"]["REQ-3"]
        path.write_text(json.dumps(inventory))
        self.previous.write_text(json.dumps(self.call(self.v1, self.old, code=3)))
        path.write_bytes(initial)
        rerun = self.call(self.v1, self.old, "--previous", self.previous, code=4)
        self.assertEqual(rerun["rerun"]["scope"], "operation")
        self.assertEqual(rerun["repeatability"]["matched"], 4)
        self.previous.write_text(json.dumps(rerun))
        audit = self.call(self.v1, self.old, "--check", self.previous)
        self.assertEqual(audit["repeatability"], rerun["repeatability"])

    def test_changed_prestate_and_duplicate_call_are_not_new_violations(self):
        raw = self.old.read_text()
        self.old.write_text(raw.replace(" -= units", " -= units + 1"))
        bad = self.call(self.v1, self.old, code=1)
        first, retry = bad["runs"][0]["records"]["A1,A1"]["steps"]
        self.assertEqual(first["status"], "violated")
        self.assertEqual(retry["status"], "unknown")
        self.old.write_text(raw.replace("            emit(**observation)", "            emit(**observation)\n"
                                        "            if number == 1 and step == 2:\n"
                                        "                emit(**dict(observation, reply='conflict'))"))
        dup = self.call(self.v1, self.old, code=3)
        first, retry = dup["runs"][0]["records"]["A4,A1"]["steps"]
        self.assertEqual(first["status"], "satisfied")
        self.assertEqual(retry["status"], "unknown")

    def test_tab_changes_checkpoint_block_even_at_equal_byte_offset(self):
        raw = self.old.read_text()
        def render(prefix):
            return raw.replace('    return "reserved"\n',
                               prefix + '# @assert count: point.Count >= 0\n    return "reserved"\n')
        self.old.write_text(render("    "))
        marked = self.call(self.v1, self.old, code=3)
        self.previous.write_text(json.dumps(marked))
        self.old.write_text(render("   \t"))
        prior = self.call(self.v1, self.old, "--previous", self.previous, code=4)["previous"]
        self.assertEqual(prior["changed_rules"], ["count"])
        self.assertIn("goal:count", prior["stale"])
        self.assertNotIn("goal:count", prior["independent_local_only"])
        self.assertFalse(prior["implementation_changed"])
        point = prior["program_rules"]["count"]
        self.assertNotEqual(point["before"]["point"], point["after"]["point"])
        self.assertEqual([point[side]["point"][1] for side in ("before", "after")], [4, 8])

    def test_legacy_point_after_a_blank_line_is_incomparable(self):
        from contracts.impact import _compare
        raw = self.old.read_text().replace('    return "reserved"\n',
                                           '    # @assert seen: true\n    return "reserved"\n')
        self.old.write_text(raw)
        saved = self.call(self.v1, self.old, code=3)
        prior = saved["manifest"]
        prior["program_rules"]["seen"]["point"] = [34, 4]
        prior["inputs"]["annotation:seen"] = "legacy"
        self.old.write_text(raw + "\n")
        current = self.call(self.v1, self.old, code=3)["manifest"]
        previous = _compare(saved, current)
        self.assertFalse(previous["changed_rules"])
        self.assertEqual(previous["program_rules_comparison"]["rules"], ["seen"])
        self.assertIn("goal:seen", previous["stale"])

    def test_same_token_different_branch_and_implicit_cycle(self):
        raw = self.old.read_text()
        def indent(n):
            return raw.replace('    return "reserved"\n', " " * n + "# @assert count: point.Count >= 0\n"
                               '    return "reserved"\n')
        self.old.write_text(indent(8))
        marked = self.call(self.v1, self.old, code=3)
        self.previous.write_text(json.dumps(marked))
        self.old.write_text(indent(4))
        prior = self.call(self.v1, self.old, "--previous", self.previous, code=4)["previous"]
        self.assertEqual(prior["changed_rules"], ["count"])
        self.assertIn("goal:count", prior["stale"])
        cycle = self.new.read_text().replace("@requires initial:", "@requires initial <- other:")
        self.new.write_text(cycle)
        (self.v2 / "reserve.py").write_text(cycle)
        blocked = self.call(self.v2, self.new, code=2)
        self.assertIn("cycle", blocked["reason"])
