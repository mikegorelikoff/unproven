"""Real dynamic runtimes, delayed sends, and incomplete observations."""
from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from contracts import protocol, qualification_checks
from contracts.compare import _program
from contracts.reserve import environment
from contracts.runners import adapters
from contracts.source import parse_source

EXAMPLES = Path(__file__).resolve().parents[1] / "examples/reserve"
CLI = Path(sys.executable).with_name("contracts")
PROGRAMS = {"javascript": "reserve.js", "ruby": "reserve.rb", "php": "reserve.php"}
TOOLS = {"javascript": "node", "ruby": "ruby", "php": "php"}


class DynamicQualification(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        for file in ("reserve.py", "requirements.json", *PROGRAMS.values()):
            shutil.copyfile(EXAMPLES / file, self.root / file)

    def cli(self, code, *extra, env=None):
        command = [CLI, "qualify", "reserve.py", "--requirements", "requirements.json",
                   "--group", "dynamic", "--javascript", "reserve.js", "--ruby", "reserve.rb",
                   "--php", "reserve.php", *extra]
        proc = subprocess.run(command, cwd=self.root, timeout=60, capture_output=True, env=env)
        self.assertEqual(proc.stderr, b"")
        result = json.loads(proc.stdout)
        self.assertEqual(proc.returncode, code, (result["status"], result.get("reason")))
        self.assertFalse(result["ci_eligible"] or result["code_checked"])
        return result

    def change(self, language, original, replacement):
        file = self.root / PROGRAMS[language]
        source = file.read_text()
        self.assertIn(original, source)
        file.write_text(source.replace(original, replacement))
        return file

    def test_dynamic_corpus_replays_and_saved_pairs(self):
        available = [lang for lang, tool in TOOLS.items() if shutil.which(tool)]
        matched = len(available) * 5
        report = self.cli(0 if matched == 15 else 3)
        self.assertEqual(report["score"], {"matched": matched, "total": 15})
        first, second = report["runs"]
        self.assertNotEqual(first["run"], second["run"])
        for run in report["runs"]:
            for lang in PROGRAMS:
                with self.subTest(run=run["run"], language=lang):
                    decision = report["languages"][lang]
                    boundary = run["boundaries"][lang]
                    corpus = run["corpus"][lang]
                    if lang not in available:
                        self.assertEqual((decision["status"], decision["matched"]), ("unknown", 0))
                        self.assertIn("unavailable", boundary["reason"])
                        self.assertEqual(corpus["control"]["observed_steps"], 0)
                        self.assertEqual(decision["reproduced"]["matched"], 0)
                        continue
                    self.assertEqual(decision["status"], "valid", decision["errors"])
                    self.assertEqual(decision["reproduced"], {"matched": 2, "total": 2})
                    self.assertEqual(boundary["status"], "satisfied")
                    value = boundary["observation"]["value"]
                    if lang == "php":
                        for name, count in (("single", 1), ("repeated", 2)):
                            self.assertEqual(value[name], {"calls": count, "types": ["string"] * count,
                                                          "events": ["A"] * count})
                    else:
                        self.assertEqual(value, {"at_return": [], "events": ["A"],
                                                 "reply": "reserved", "barrier": True})
                    for variant, count in (("control", 0), ("duplicate-event", 62),
                                           ("ignore-conflict", 116), ("missing-journal", 0)):
                        summary = corpus[variant]
                        self.assertEqual(summary["reference"], report["reference"])
                        self.assertEqual((summary["traces"], summary["observed_steps"]), (258, 726))
                        self.assertEqual(summary["failed_traces"], count)
                        self.assertEqual(summary["checkpoint"]["checked"], 726)
                        self.assertEqual(summary["checkpoint"]["status"], "satisfied")
                    self.assertEqual(corpus["missing-journal"]["unknown_traces"], 258)
                    for variant, rule, units in (("duplicate-event", "INV-1", 1), ("ignore-conflict", "REQ-2", 2)):
                        replay = run["replays"][lang][variant]
                        self.assertTrue(replay["credited"])
                        self.assertNotEqual(replay["run"], corpus[variant]["run"])
                        failure = replay["first_failure"]
                        self.assertEqual(failure["id"], "reserve/v1/" + rule)
                        self.assertEqual(failure["cause"], variant)
                        self.assertEqual(failure["steps"], [{"key": "A", "units": 1}, {"key": "A", "units": units}])
                    cases = {r["case"]: r["status"] for r in run["records"] if r["language"] == lang}
                    self.assertEqual(cases, {"success": "satisfied", "domain-error": "satisfied",
                                             "replay": "satisfied", "effect": "violated",
                                             "missing-observation": "unknown"})
                    source = parse_source(self.root / PROGRAMS[lang])
                    line = str(source.single().rules["available"].line)
                    repeat = next(r for r in run["records"] if r["language"] == lang and r["case"] == "replay")
                    self.assertEqual([s["observation"]["points"] for s in repeat["steps"]],
                                     [{line: [{"point.Stock": 3}]}, {line: [{"point.Stock": 2}]}])
                    for probe in run["profiles"]:
                        self.assertEqual(probe["results"][lang]["observation"]["value"], probe["input"])

        if available:
            for field in ("missing", "method", "scope", "wrong-twice", "point"):
                with self.subTest(change=field):
                    saved = deepcopy(report)
                    for run in saved["runs"] if field == "wrong-twice" else saved["runs"][1:]:
                        records = run["records"]
                        row = next(r for r in records if r["language"] == available[0] and r["case"] == "success")
                        if field == "missing":
                            records.remove(row)
                        elif field == "wrong-twice":
                            row["status"] = "violated"
                        elif field == "point":
                            del row["steps"][0]["observation"]["points"]
                        else:
                            row[field] = "code-ir"
                    (self.root / "saved.json").write_text(json.dumps(saved))
                    checked = self.cli(3, "--check", "saved.json")
                    self.assertEqual(checked["score"], {"matched": matched - 1, "total": 15})

            lang = available[0]
            saved = deepcopy(report)
            saved["runs"][1]["corpus"][lang]["duplicate-event"]["status"] = "unknown"
            (self.root / "saved.json").write_text(json.dumps(saved))
            checked = self.cli(3, "--check", "saved.json")
            self.assertFalse(checked["runs"][1]["replays"][lang]["duplicate-event"]["credited"])
            self.assertEqual(checked["languages"][lang]["reproduced"], {"matched": 1, "total": 2})

        (self.root / "saved.json").write_text(json.dumps(report))
        for original, replacement, rules in (("point.Stock >= 0", "point.Stock >= -1", ["reserve/v1/available"]),
                                             ("state.stock -= units", "state.stock -= 1", [])):
            file = self.change("javascript", original, replacement)
            checked = self.cli(4, "--check", "saved.json")
            self.assertEqual(checked["status"], "stale")
            change = checked["changes"]["javascript"]
            self.assertEqual(change["changed_rules"], rules)
            self.assertEqual(change["implementation_changed"], not rules)
            shutil.copyfile(EXAMPLES / file.name, file)

    def test_dynamic_unvisited_entry_never_reuses_previous_snapshot(self):
        self.change("javascript", "// @assert available: point.Stock >= 0",
                    "if (state.stock === 3) {\n    // @assert available: point.Stock >= 0\n  }")
        self.change("ruby", "# @assert available: point.Stock >= 0", "# missing checkpoint")
        self.change("php", "// @assert available: point.Stock >= 0", "// missing checkpoint")
        report = self.cli(3)
        for run in report["runs"]:
            for lang in PROGRAMS:
                self.assertEqual(report["languages"][lang]["status"], "unknown")
                point = run["corpus"][lang]["control"]["checkpoint"]
                self.assertEqual(point["status"], "unknown")
                self.assertTrue(point["reason"])
            if shutil.which("node"):
                replay = next(r for r in run["records"] if r["language"] == "javascript" and r["case"] == "replay")
                self.assertTrue(replay["steps"][0]["observation"]["points"])
                self.assertEqual(replay["steps"][1]["observation"]["points"], {})
            for lang in ("ruby", "php"):
                self.assertEqual(report["languages"][lang]["matched"], 0)

    def test_dynamic_missing_runtimes_do_not_reduce_denominator(self):
        result = self.cli(3, env=dict(os.environ, PATH=str(self.root)))
        self.assertEqual(result["score"], {"matched": 0, "total": 15})
        for lang in PROGRAMS:
            self.assertEqual(result["languages"][lang]["status"], "unknown")
            self.assertIn("unavailable", result["runs"][0]["boundaries"][lang]["reason"])

    def test_dynamic_additional_send_while_waiting_and_after_close(self):
        steps = [[{"key": "A", "units": 1}, {"key": "B", "units": 2}]]
        for late in (False, True):
            with self.subTest(after_close=late):
                dispatch = "setImmediate(() => dispatch(key))"
                if late:
                    dispatch = "setImmediate(() => " + dispatch + ")"
                file = self.change("javascript", "    dispatch(key)",
                                   "    if (state.stock === 0) " + dispatch + "\n    dispatch(key)")
                source = parse_source(file)
                shutil.copyfile(EXAMPLES / file.name, file)
                with adapters({"javascript": source}, {"javascript": _program(source, "javascript")}) as bound:
                    if not shutil.which("node"):
                        self.assertIn("unavailable", bound["javascript"].error)
                        continue
                    raw, error = protocol.execute(bound["javascript"], "calls", "control", steps,
                                                  environment=environment())
                if late:
                    self.assertIn("sender registered after completion", error)
                else:
                    self.assertIsNone(error)
                    _, second = protocol.observations(raw, "calls", "javascript", steps)
                    self.assertEqual(second[-1]["delta"], ["B", "B"])

    def test_dynamic_repeated_checkpoint_keeps_both_visits(self):
        self.change("javascript", "// @assert available: point.Stock >= 0",
                    "for (let i = 0; i < 2; i++) {\n    // @assert available: point.Stock >= 0\n  }")
        self.change("ruby", "# @assert available: point.Stock >= 0",
                    "i = 0\n  while i < 2\n    i += 1\n    # @assert available: point.Stock >= 0\n  end")
        self.change("php", "// @assert available: point.Stock >= 0",
                    "for ($i = 0; $i < 2; ++$i) {\n        // @assert available: point.Stock >= 0\n    }")
        report = self.cli(3)
        for lang, tool in TOOLS.items():
            self.assertEqual(report["languages"][lang]["status"], "unknown")
            if shutil.which(tool):
                row = next(r for r in report["runs"][0]["records"] if r["language"] == lang and r["case"] == "success")
                [visits] = row["steps"][0]["observation"]["points"].values()
                self.assertEqual(visits, [{"point.Stock": 3}, {"point.Stock": 3}])

    def test_dynamic_removed_barriers_and_wrong_sender_type(self):
        for lang, original, replacement in (("javascript", "await job !== true", "job !== true"),
                                           ("ruby", "jobs.map(&:value)", "jobs"),
                                           ("php", "$dispatch($key);", "$dispatch(1);")):
            with self.subTest(language=lang):
                source = parse_source(self.change(lang, original, replacement))
                with adapters({lang: source}, {lang: _program(source, lang)}, 10000) as bound:
                    result = qualification_checks.boundary(bound[lang])
                mismatch = lang == "php" and shutil.which(TOOLS[lang])
                self.assertEqual(result["status"], "violated" if mismatch else "unknown")
                if not shutil.which(TOOLS[lang]):
                    self.assertIn("unavailable", result["reason"])
                elif lang == "php":
                    self.assertEqual(result["observation"]["value"]["repeated"]["types"], ["integer", "integer"])
                else:
                    self.assertIn("complete", result["reason"])

    def test_dynamic_crash_timeout_and_lost_control_journal(self):
        self.change("javascript", "const request =", "if (variant === 'missing-journal') "
                    "await new Promise(resolve => setTimeout(resolve, 30000))\n    const request =")
        self.change("javascript", "variant !== 'missing-journal'", "variant !== 'control' && variant !== 'missing-journal'")
        self.change("ruby", "request = variant", "exit(8) if variant == 'boundary/v1'\n    request = variant")
        report = self.cli(3, "--timeout-ms", "1000")
        for run in report["runs"]:
            self.assertEqual(report["languages"]["javascript"]["status"], "unknown")
            self.assertEqual(report["languages"]["ruby"]["status"], "unknown")
            reason = run["boundaries"]["ruby"]["reason"]
            self.assertIn("exit 8" if shutil.which("ruby") else "unavailable", reason)
            if shutil.which("node"):
                control = run["corpus"]["javascript"]["control"]
                self.assertEqual(control["unknown_traces"], 258)
                self.assertIn("journal", control["reason"])
                lost = run["corpus"]["javascript"]["missing-journal"]
                self.assertIn("timeout", lost["reason"])
                self.assertEqual(lost["observed_steps"], 0)
            if shutil.which("ruby"):
                self.assertEqual(report["languages"]["ruby"]["matched"], 5)

    def test_unbraced_branch_is_never_an_unconditional_checkpoint(self):
        self.change("javascript", "// @assert available: point.Stock >= 0",
                    "if (state.stock === 3)\n    // @assert available: point.Stock >= 0\n    void 0")
        report = self.cli(3)
        self.assertEqual(report["languages"]["javascript"]["matched"], 0)
        if shutil.which("node"):
            self.assertIn("block", report["runs"][0]["corpus"]["javascript"]["control"]["execution_error"])

    @unittest.skipUnless(shutil.which("ruby"), "Ruby required")
    def test_ruby_rejects_reuse_of_a_closed_sender(self):
        file = self.change("ruby", "  prior = state[:accepted][key]",
                           "  state[:old].call(key) if state[:old]\n  state[:old] = dispatch\n"
                           "  prior = state[:accepted][key]")
        source = parse_source(file)
        with adapters({"ruby": source}, {"ruby": _program(source, "ruby")}) as bound:
            steps = [[dict(key="A", units=1)] * 2]
            _, error = protocol.execute(bound["ruby"], "calls", "control", steps, environment=environment())
        self.assertIn("sender registered after completion", error or "")

    def test_incomplete_php_sender_is_not_a_complete_counterexample(self):
        packet = dict(type="observe", run="abc", trace=1, step=1, call="1:1", complete=True,
                      value=qualification_checks.expected("php"))
        qualification_checks.check_boundary(packet, "abc", "php")
        for field in ("events", "types"):
            broken = deepcopy(packet)
            broken["value"]["repeated"][field].pop()
            with self.assertRaisesRegex(ValueError, "incomplete"):
                qualification_checks.check_boundary(broken, "abc", "php")
        packet["value"]["repeated"]["types"][1] = "integer"
        with self.assertRaises(qualification_checks.BoundaryMismatch):
            qualification_checks.check_boundary(packet, "abc", "php")

    @unittest.skipUnless(shutil.which("node"), "Node required")
    def test_lost_original_observation_revokes_replay(self):
        report = self.cli(0 if all(shutil.which(tool) for tool in TOOLS.values()) else 3)
        for field in ("complete", "events", "record", "observation"):
            with self.subTest(field=field):
                saved = deepcopy(report)
                records = saved["runs"][1]["records"]
                row = next(r for r in records if r["language"] == "javascript" and r["case"] == "effect")
                if field == "record":
                    records.remove(row)
                elif field == "observation":
                    row["steps"][1]["observation"] = None
                elif field == "complete":
                    row["steps"][1]["observation"]["complete"] = False
                else:
                    del row["steps"][1]["observation"][field]
                if field == "record":
                    first = saved["runs"][0]["records"]
                    first.remove(next(r for r in first if r["language"] == "javascript" and r["case"] == "effect"))
                (self.root / "saved.json").write_text(json.dumps(saved))
                checked = self.cli(3, "--check", "saved.json")
                self.assertEqual(checked["score"]["matched"], report["score"]["matched"] - 1)
                run = checked["runs"][1]
                if field != "record":
                    case = next(r for r in run["records"] if r["language"] == "javascript" and r["case"] == "effect")
                    self.assertEqual(case["status"], "unknown")
                    self.assertEqual(case["steps"][1]["checks"]["delta"]["status"], "unknown")
                self.assertFalse(run["replays"]["javascript"]["duplicate-event"]["credited"])
                self.assertTrue(run["replays"]["javascript"]["ignore-conflict"]["credited"])
                self.assertEqual(checked["languages"]["javascript"]["reproduced"]["matched"], 1)
