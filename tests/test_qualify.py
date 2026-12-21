"""Public CLI, clean reserve processes, strict profile responses and fixed pairs."""
from copy import deepcopy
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
MAX = 2**53 - 1
LANGUAGES = ("python", "typescript")


class Qualification(unittest.TestCase):
    def test_qualification_binds_owner_and_compares_legacy_reference(self):
        from contracts.compare import _program
        from contracts.qualify import _changes
        from contracts.source import parse_source
        old, new = {}, {}
        for lang, suffix, owner in (("java", "java", "Main"), ("c_sharp", "cs", "Program")):
            path = EXAMPLES / ("reserve." + suffix)
            edit = path.read_text().replace("class " + owner, "class Replacement")
            old[lang] = _program(parse_source(path), lang)
            new[lang] = _program(parse_source(path, data=edit.encode()), lang)
        a = dict(source="same", implementation="same", verifier="old", rules={"seen": "old"}, requirements={})
        b = dict(a, verifier="new", rules={"seen": "new"}, checkpoint_slots=["seen"])
        changes = _changes(dict(model=a, programs=old), dict(model=b, programs=new))
        self.assertEqual(changes["reference"]["changed_rules"], [])
        for lang in old:
            self.assertEqual(changes[lang]["changed_rules"], sorted(old[lang]["rules"]))

    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name)
        cls.reference = cls.root / "reference.py"
        cls.reference.write_text('raise RuntimeError("rules must never execute")\n' + PY.read_text())

    def write(self, name, data):
        file = self.root / name
        file.write_text(data if isinstance(data, str) else json.dumps(data))
        return file

    def cli(self, exit_code, *extra, python=PY, typescript=TS, reference=None, requirements=REQ, env=None):
        command = [CLI, "qualify", "--python", python, "--typescript", typescript]
        if "--profile" not in extra:
            command.extend([reference or self.reference, "--requirements", requirements])
        proc = subprocess.run([*command, *extra], cwd=self.root, timeout=30, capture_output=True, env=env)
        self.assertEqual(proc.stderr, b"")
        self.assertEqual(len(proc.stdout.splitlines()), 1)
        result = json.loads(proc.stdout)
        self.assertEqual(proc.returncode, exit_code, (result["status"], result.get("reason")))
        self.assertTrue(result["local"])
        self.assertFalse(result["ci_eligible"] or result["code_checked"])
        return result

    def test_two_clean_runs_five_cases_and_saved_pairs(self):
        report = self.cli(0)
        self.assertEqual(report["status"], "valid")
        self.assertEqual(report["owner_decision"]["status"], "pending")
        self.assertEqual(report["score"], {"matched": 10, "total": 10})
        self.assertEqual(len(report["runs"]), 2)
        process_ids = set()
        for run in report["runs"]:
            self.assertEqual(len(run["records"]), 10)
            for lang in LANGUAGES:
                cases = {r["case"]: r for r in run["records"] if r["language"] == lang}
                self.assertEqual({name: row["status"] for name, row in cases.items()},
                                 {"success": "satisfied", "domain-error": "satisfied", "replay": "satisfied",
                                  "effect": "violated", "missing-observation": "unknown"})
                first = cases["success"]["steps"][0]
                self.assertEqual(first["actual"]["before"], {"stock": 3, "accepted": {}})
                self.assertEqual(first["actual"]["after"], {"stock": 2, "accepted": {"A": 1}})
                self.assertEqual(first["observation"]["events_before"], [])
                self.assertEqual(first["observation"]["events"], ["A"])
                second = cases["domain-error"]["steps"][1]
                self.assertEqual((second["actual"]["reply"], second["actual"]["delta"]), ("conflict", []))
                for name, delta in (("replay", []), ("effect", ["A"])):
                    step = cases[name]["steps"][1]
                    self.assertEqual(step["observation"]["reply"], "reserved")
                    self.assertEqual(step["observation"]["events_before"], ["A"])
                    self.assertEqual(step["observation"]["events"], ["A"] + delta)
                    self.assertEqual(step["actual"]["delta"], delta)
                    self.assertEqual(step["expected"]["rule"], "reserve/v1/INV-1")
                checks = cases["missing-observation"]["steps"][0]["checks"]
                self.assertEqual(checks["reply"]["status"], "satisfied")
                self.assertIn("journal", checks["delta"]["reason"])
                corpus = run["corpus"][lang]
                for variant, count in (("control", 0), ("duplicate-event", 62),
                                       ("ignore-conflict", 116), ("missing-journal", 0)):
                    summary = corpus[variant]
                    process_ids.add(summary["run"])
                    self.assertEqual(summary["reference"], report["reference"])
                    self.assertEqual((summary["traces"], summary["observed_steps"]), (258, 726))
                    self.assertEqual(summary["failed_traces"], count)
                self.assertEqual(corpus["missing-journal"]["unknown_traces"], 258)
                self.assertEqual(corpus["ignore-conflict"]["first_failure"]["id"], "reserve/v1/REQ-2")
        self.assertEqual(len(process_ids), 16)
        self.assertEqual(self.cli(0, "--check", self.write("good.json", report))["runs"], report["runs"])

        for change in ("missing", "method", "scope", "wrong-twice", "duplicate", "call", "type", "whole-run",
                       "same-run", "invalid-row"):
            with self.subTest(change=change):
                saved = deepcopy(report)
                rows = saved["runs"][1]["records"]
                if change == "missing":
                    rows.pop()
                elif change in ("method", "scope"):
                    rows[-1][change] = "code-ir"
                elif change == "wrong-twice":
                    for run in saved["runs"]:
                        run["records"][-1]["status"] = "satisfied"
                elif change == "duplicate":
                    rows.append(rows[-1])
                elif change == "call":
                    rows[-1]["steps"][0]["observation"]["call"] = "2:1"
                elif change == "type":
                    rows[-1]["steps"][0]["actual"]["after"]["accepted"]["A"] = True
                elif change == "whole-run":
                    saved["runs"].pop()
                elif change == "same-run":
                    saved["runs"][1] = saved["runs"][0]
                else:
                    rows[-1]["case"] = []
                checked = self.cli(3, "--check", self.write("changed.json", saved))
                expected = 0 if change in ("whole-run", "same-run") else 9
                self.assertEqual(checked["score"], {"matched": expected, "total": 10})
                pair = checked["pairs"][-1]
                self.assertEqual((pair["language"], pair["case"]), ("typescript", "missing-observation"))
                self.assertTrue(pair["errors"])

        for change, code in (("copied", 3), ("shared", 3), ("protocol", 4), ("scope", 2),
                             ("profile-scope", 3), ("profile-version", 3), ("profile-missing", 3)):
            with self.subTest(change=change):
                saved = deepcopy(report)
                probe = saved["runs"][1]["profiles"][0]
                if change == "copied":
                    saved["runs"][1]["profiles"] = saved["runs"][0]["profiles"]
                elif change == "shared":
                    before, after = (probe["results"][lang] for lang in LANGUAGES)
                    after["run"] = after["observation"]["run"] = before["run"]
                elif change == "protocol":
                    saved["inputs"]["protocol"] = True
                elif change == "scope":
                    saved["scope"] = "unrestricted"
                elif change == "profile-scope":
                    probe["scope"] = "unrestricted"
                elif change == "profile-version":
                    probe["protocol"] = True
                else:
                    saved["runs"][1]["profiles"].pop()
                checked = self.cli(code, "--check", self.write("invalid.json", saved))
                if code == 3:
                    self.assertEqual(checked["score"], {"matched": 10, "total": 10})
                    self.assertIn("profile", checked["reason"])

        changed = self.write("body.py", PY.read_text().replace('if variant == "duplicate-event":', 'if True:'))
        stale = self.cli(4, "--check", self.root / "good.json", python=changed)
        self.assertTrue(stale["changes"]["python"]["implementation_changed"])
        self.assertEqual(stale["changes"]["python"]["changed_rules"], [])

    def test_check_changed_files_without_reusing_old_results(self):
        saved = self.write("original.json", self.cli(0))
        for field in ("requirements", "reference", "python"):
            broken = self.write("unusable.py", "pass")
            stale = self.cli(4, "--check", saved, **{field: broken})
            self.assertEqual(stale["changed_files"], [field])
            self.assertNotIn("runs", stale)
        reference = self.reference.read_text()
        weaker = reference.replace("new.Units == old.Units && effects.Count == 0",
                                   "new.Units == old.Units && effects.Count >= 0", 1)
        drift = self.cli(4, "--check", saved, reference=self.write("weak.py", weaker))["changes"]["reference"]
        self.assertEqual(drift["changed_rules"], ["reserve/v1/INV-1"])
        self.assertFalse(drift["implementation_changed"])
        body = reference.replace('if variant == "duplicate-event":', 'if True:')
        drift = self.cli(4, "--check", saved, reference=self.write("body.py", body))["changes"]["reference"]
        self.assertTrue(drift["implementation_changed"])
        self.assertEqual(drift["changed_rules"], [])
        requirements = json.loads(REQ.read_bytes())
        requirements["requirements"][0]["revision"] += 1
        edited = self.write("next.json", requirements)
        drift = self.cli(4, "--check", saved, requirements=edited)["changes"]["reference"]
        self.assertEqual(drift["changed_requirements"], ["REQ-1"])

    def test_unavailable_runtime_is_not_an_observed_call(self):
        probe = self.cli(3, "--profile", '{"integer":1,"wide":"1"}', env=dict(os.environ, PATH=str(self.root)))
        self.assertEqual((probe["calls"], probe["attempts"]), (1, 2))
        self.assertEqual(probe["results"]["python"]["status"], "satisfied")
        self.assertIsNone(probe["results"]["typescript"]["observation"])
        self.assertIn("node", probe["results"]["typescript"]["reason"])

    def test_boundary_inputs_and_real_responses(self):
        for value in (dict(integer=MAX, wide="9007199254740992"),
                      dict(integer=-MAX, wide="1", optional=None),
                      dict(integer=1, wide="-9007199254740993", optional=""),
                      dict(integer=0, wide="0", optional="й\n🙂")):
            result = self.cli(0, "--profile", json.dumps(value))
            self.assertEqual(result["calls"], 2)
            for lang in LANGUAGES:
                observation = result["results"][lang]["observation"]
                self.assertEqual(observation["value"], value)
                self.assertEqual(observation["run"], result["results"][lang]["run"])

    def test_rejection_does_not_invoke_either_program(self):
        marker = self.root / "must-not-exist"
        python = self.write("sentinel.py", f'open({str(marker)!r}, "w").close()\n' + PY.read_text())
        typescript = self.write("sentinel.ts", "import { writeFileSync } from 'node:fs'\n"
                                f"writeFileSync({str(marker)!r}, '')\n" + TS.read_text())
        invalid = [json.dumps({"integer": x, "wide": "1"}) for x in (MAX + 1, -MAX - 1, True, 1.0, "1")]
        invalid += [json.dumps({"integer": 1, "wide": x}) for x in (1, "+1", "01", "-0", "١", "", "1\n")]
        invalid += ['{"integer":1,"wide":"1","wide":"1"}', '{"integer":1,"wide":',
                    '{"integer":1}', '[]', '{"integer":1,"wide":"1","optional":false}']
        for text in invalid:
            with self.subTest(text=text):
                result = self.cli(2, "--profile", text, python=python, typescript=typescript)
                self.assertEqual((result["status"], result["calls"], result["results"]), ("invalid", 0, {}))
                self.assertTrue(result["reason"])
                self.assertFalse(marker.exists())

    def test_typescript_annotation_does_not_repair_a_broken_response(self):
        for mutation, reason in (
                ("return { integer, wide, optional: optional ?? null }", "optional"),
                ("return { integer } as Profile", "wide"),
                ("return { integer, wide: String(Number(wide)), optional }", "wide"),
                ("return { integer: true, wide, optional } as Profile", "integer")):
            with self.subTest(mutation=mutation):
                data = TS.read_text().replace("return { integer, wide, optional }", mutation)
                result = self.cli(3, "--profile", '{"integer":1,"wide":"9007199254740993"}',
                                  typescript=self.write("bad.ts", data))
                self.assertEqual(result["results"]["python"]["status"], "satisfied")
                self.assertEqual(result["results"]["typescript"]["status"], "unknown")
                self.assertIn(reason, result["results"]["typescript"]["reason"])
        data = PY.read_text().replace('print(json.dumps(data))',
                                      '''print(json.dumps(data).replace('"wide":', '"wide":"1","wide":'))''')
        result = self.cli(3, "--profile", '{"integer":1,"wide":"1"}', python=self.write("bad.py", data))
        self.assertIn("duplicate JSON key", result["results"]["python"]["reason"])

    def test_wrong_protocol_and_crash_are_not_expected_absence(self):
        wrong = self.write("version.py", PY.read_text().replace("version=1", "version=True"))
        probe = self.cli(3, "--profile", '{"integer":1,"wide":"1"}', python=wrong)
        self.assertIn("capabilities.version", probe["reason"])
        for data, reason in ((PY.read_text().replace("version=1", "version=2"), "version"),
                             (PY.read_text().replace('before = list(state["events"])',
                                                     'before = state["events"]'), "snapshot"),
                             (PY.read_text().replace('state = dict(stock=3',
                                                     'if trace["variant"] == "missing-journal": sys.exit(7)\n'
                                                     '        state = dict(stock=3'), "adapter exit")):
            with self.subTest(reason=reason):
                result = self.cli(3, python=self.write("broken.py", data))
                self.assertLess(result["score"]["matched"], 10)
                corpus = result["runs"][0]["corpus"]["python"]
                summary = corpus["control" if reason != "adapter exit" else "missing-journal"]
                self.assertIn(reason, summary["reason"])

    def test_correct_totals_do_not_hide_wrong_observations_on_key_b(self):
        source = PY.read_text()
        mutations = (
            ("ignore-conflict", 116, 'return "reserved" if variant == "ignore-conflict" else "conflict"',
             'return ("insufficient" if key == "B" else "reserved") if variant == "ignore-conflict" else "conflict"'),
            ("duplicate-event", 62, 'state["events"].append(key)\n    elif',
             'state["events"].append("A")\n    elif'),
            ("control", 0, 'observation["events_before"] = before',
             'if key == "A": observation["events_before"] = before'),
        )
        for variant, count, old, new in mutations:
            with self.subTest(variant=variant):
                result = self.cli(3, python=self.write("other.py", source.replace(old, new)))
                self.assertEqual(result["status"], "unknown")
                self.assertEqual(result["score"], {"matched": 10, "total": 10})
                for run in result["runs"]:
                    summary = run["corpus"]["python"][variant]
                    self.assertEqual(summary["failed_traces"], count)
                    self.assertIn(" at ", summary["corpus_issue"])
