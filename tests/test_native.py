"""Exercise compiled native adapters through the installed command outside the source tree."""
from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

EXAMPLES = Path(__file__).resolve().parents[1] / "examples/reserve"
CLI = Path(sys.executable).with_name("contracts")
FILES = {"c": EXAMPLES / "reserve.c", "cpp": EXAMPLES / "reserve.cpp"}


class NativeQualification(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.sources = {name: shutil.copyfile(path, self.root / path.name) for name, path in FILES.items()}

    def qualify(self, *args, env=None, code=0):
        command = [CLI, "qualify", "--group", "native", "--c", self.sources["c"], "--cpp", self.sources["cpp"]]
        if "--profile" not in args:
            command.extend([EXAMPLES / "reserve.py", "--requirements", EXAMPLES / "requirements.json"])
        proc = subprocess.run([*command, *args], cwd=self.root, env=env, capture_output=True, timeout=60)
        self.assertEqual(proc.stderr, b"")
        result = json.loads(proc.stdout)
        self.assertEqual(proc.returncode, code, result.get("reason"))
        self.assertTrue(result["local"])
        self.assertFalse(result["ci_eligible"] or result["code_checked"])
        return result

    def change(self, language, old, new):
        path = self.sources[language]
        data = path.read_text()
        self.assertIn(old, data)
        path.write_text(data.replace(old, new, 1))

    def test_two_runs_observe_real_operations_and_replay_both_prefixes(self):
        available = shutil.which("pkg-config") and subprocess.run(
            ["pkg-config", "--exists", "json-c"], env={"PATH": os.environ.get("PATH", os.defpath)}).returncode == 0
        missing = [lang for lang, compiler in (("c", "cc"), ("cpp", "c++"))
                   if not available or not shutil.which(compiler)]
        report = self.qualify(code=3 if missing else 0)
        self.assertEqual(report["score"], {"matched": 10 - 5 * len(missing), "total": 10})
        self.assertEqual(len(report["runs"]), 2)
        processes = set()
        for run in report["runs"]:
            self.assertEqual(len(run["records"]), 10)
            for lang in FILES:
                boundary = run["boundaries"][lang]
                summary = report["languages"][lang]
                if lang in missing:
                    self.assertEqual(summary["status"], "unknown")
                    self.assertTrue(boundary["reason"])
                    continue
                self.assertEqual(summary["reproduced"], {"matched": 2, "total": 2})
                self.assertEqual(boundary["status"], "satisfied")
                value = boundary["observation"]["value"]
                if lang == "c":
                    self.assertTrue(value["rejected"] and value["accepted"])
                    self.assertEqual(value["reads_on_reject"], 0)
                    self.assertEqual(value["writes_on_reject"], [])
                    self.assertEqual((value["before"], value["writes"], value["after"]), (65, [66, 65], 65))
                    self.assertEqual(value["releases"], ["owner"])
                else:
                    self.assertEqual(value["exception"], "dispatch failed")
                    self.assertEqual(value["events"], ["A", "A"])
                    self.assertEqual(value["origins"], ["body", "unwind"])
                corpus = run["corpus"][lang]
                for variant, count in (("control", 0), ("duplicate-event", 62),
                                       ("ignore-conflict", 116), ("missing-journal", 0)):
                    data = corpus[variant]
                    processes.add(data["run"])
                    self.assertEqual(data["reference"], report["reference"])
                    self.assertEqual((data["traces"], data["observed_steps"], data["failed_traces"]),
                                     (258, 726, count))
                    self.assertEqual(data["checkpoint"]["checked"], 726)
                    self.assertEqual(data["checkpoint"]["status"], "satisfied")
                self.assertEqual(corpus["missing-journal"]["unknown_traces"], 258)
                cases = {r["case"]: r for r in run["records"] if r["language"] == lang}
                step = cases["missing-observation"]["steps"][0]
                self.assertEqual(step["checks"]["reply"]["status"], "satisfied")
                self.assertEqual(step["checks"]["delta"]["status"], "unknown")
                self.assertNotIn("events", step["observation"])
                self.assertEqual(cases["domain-error"]["steps"][1]["actual"]["reply"], "conflict")
                self.assertEqual(cases["replay"]["steps"][1]["actual"]["delta"], [])
                self.assertEqual(cases["effect"]["steps"][1]["actual"]["delta"], ["A"])
                point = next(i for i, line in enumerate(FILES[lang].read_text().splitlines(), 1)
                             if "// @assert available:" in line)
                self.assertEqual(cases["success"]["steps"][0]["observation"]["points"],
                                 {str(point): [{"point.Stock": 3}]})
                for variant, clause, units, wanted, got in (("duplicate-event", "INV-1", 1, [], ["A"]),
                                                           ("ignore-conflict", "REQ-2", 2, "conflict", "reserved")):
                    replay = run["replays"][lang][variant]
                    processes.add(replay["run"])
                    self.assertTrue(replay["credited"])
                    failure = replay["first_failure"]
                    self.assertEqual((failure["id"], failure["cause"]), ("reserve/v1/" + clause, variant))
                    self.assertEqual(failure["steps"], [{"key": "A", "units": 1}, {"key": "A", "units": units}])
                    self.assertEqual((failure["step"], failure["expected"], failure["observed"]), (2, wanted, got))
                for probe in run["profiles"]:
                    self.assertEqual(probe["results"][lang]["observation"]["value"], probe["input"])
        self.assertEqual(len(processes), 12 * (2 - len(missing)))
        if missing:
            return

        saved = self.root / "saved.json"
        for field in ("missing", "method", "scope", "wrong-twice", "control-journal"):
            with self.subTest(field=field):
                changed = deepcopy(report)
                rows = changed["runs"][1]["records"]
                if field == "missing":
                    rows.pop(0)
                elif field == "wrong-twice":
                    for run in changed["runs"]:
                        run["records"][0]["status"] = "violated"
                elif field == "control-journal":
                    rows[0]["steps"][0]["observation"].pop("events")
                else:
                    rows[0][field] = "code-ir"
                saved.write_text(json.dumps(changed))
                checked = self.qualify("--check", saved, code=3)
                self.assertEqual(checked["score"], {"matched": 9, "total": 10})
                if field == "control-journal":
                    row = checked["runs"][1]["records"][0]
                    self.assertEqual(row["status"], "unknown")
                    checks = row["steps"][0]["checks"]
                    self.assertEqual(checks["reply"]["status"], "satisfied")
                    self.assertEqual(checks["delta"]["status"], "unknown")
                    self.assertTrue(checks["delta"]["reason"])

        saved.write_text(json.dumps(report))
        self.change("c", "state->stock -= units", "state->stock += units")
        self.change("cpp", "old.Units && effects.Count == 0", "old.Units && effects.Count >= 0")
        drift = self.qualify("--check", saved, code=4)["changes"]
        self.assertTrue(drift["c"]["implementation_changed"])
        self.assertEqual(drift["c"]["changed_rules"], [])
        self.assertFalse(drift["cpp"]["implementation_changed"])
        self.assertEqual(drift["cpp"]["changed_rules"], ["reserve/v1/INV-1"])

    def test_boundary_violation_blocks_even_with_correct_corpus(self):
        self.change("c", "if (length == 0", "(void)load_byte(buffer);\n    if (length == 0")
        self.change("cpp", 'sender.send(std::uncaught_exceptions() ? "unwind" : "normal");', "")
        report = self.qualify(code=3)
        for lang in FILES:
            self.assertEqual(report["languages"][lang]["status"], "unknown")
            for run in report["runs"]:
                boundary = run["boundaries"][lang]
                if report["inputs"]["programs"][lang]["runtime"] == "unavailable":
                    self.assertEqual(boundary["status"], "unknown")
                    self.assertIsNone(boundary["observation"])
                    continue
                self.assertEqual(boundary["status"], "violated")
                self.assertTrue(boundary["reason"])
                self.assertEqual(run["corpus"][lang]["control"]["status"], "satisfied")
                detail = boundary["observation"]["value"]
                if lang == "c":
                    self.assertEqual(detail["reads_on_reject"], 1)
                else:
                    self.assertEqual(detail["events"], ["A"])

    def test_missing_and_repeated_entry_visits(self):
        point = "observe_stock(state, __LINE__ - 1);"
        self.change("c", point, f"for (int i = 0; i < 2; ++i) {point}")
        self.change("cpp", point, "")
        report = self.qualify(code=3)
        for lang in FILES:
            self.assertEqual(report["languages"][lang]["status"], "unknown")
            for run in report["runs"]:
                check = run["corpus"][lang]["control"]["checkpoint"]
                self.assertEqual(check["status"], "unknown")
                self.assertIn("entry snapshot", check["reason"])
                if report["inputs"]["programs"][lang]["runtime"] != "unavailable":
                    row = next(r for r in run["records"] if r["language"] == lang and r["case"] == "success")
                    visits = row["steps"][0]["observation"]["points"].values()
                    self.assertEqual(sum(map(len, visits)), 2 if lang == "c" else 0)

    def test_rejected_writes_are_separate_and_thrown_operation_keeps_its_event(self):
        self.change("c", "if (length == 0 || length > buffer->capacity) return false;\n"
                         "    unsigned char before = load_byte(buffer);",
                         "if (length == buffer->capacity) return true;\n    unsigned char before = 65;")
        self.change("c", "store_byte(buffer, before);\n    return true;", "store_byte(buffer, before);\n    return false;")
        self.change("cpp", 'held = units;\n    dispatch(state->events, key);',
                           'held = units;\n    dispatch(state->events, key);\n'
                           '    if (mode == "control") throw std::runtime_error("after send");')
        report = self.qualify(code=3)
        for lang in FILES:
            self.assertEqual(report["languages"][lang]["status"], "unknown")
            if report["inputs"]["programs"][lang]["runtime"] == "unavailable":
                continue
            for run in report["runs"]:
                if lang == "c":
                    result = run["boundaries"]["c"]
                    self.assertEqual(result["status"], "violated")
                    value = result["observation"]["value"]
                    self.assertEqual(value["writes_on_reject"], [66, 65])
                    self.assertGreater(value["reads_on_reject"], 0)
                    self.assertEqual(value["writes"], [])
                else:
                    case = next(r for r in run["records"] if r["language"] == lang and r["case"] == "success")
                    packet = case["steps"][0]["observation"]
                    self.assertEqual(packet["exception"], "after send")
                    self.assertEqual(packet["events"], ["A"])
                    self.assertEqual(case["status"], "unknown")
                    self.assertIsNone(run["corpus"][lang]["control"]["execution_error"])

    def test_timeout_preserves_earlier_failure_and_live_missing_journal_only_loses_effect(self):
        self.change("c", "#include <stdbool.h>", "#include <stdbool.h>\n#include <unistd.h>")
        self.change("c", "if (state->accepted[key]", 'if (!strcmp(variant, "control")) {\n'
                                                   '        if (units == 2) sleep(15);\n'
                                                   '        return "insufficient";\n'
                                                   "    }\n    if (state->accepted[key]")
        self.change("cpp", "int &held", 'if (mode == "control") {\n'
                                        '        json_object_put(state->events);\n'
                                        '        state->events = nullptr;\n'
                                        '    }\n    int &held')
        report = self.qualify("--timeout-ms", "900", code=3)
        for lang in FILES:
            self.assertEqual(report["languages"][lang]["status"], "unknown")
            if report["inputs"]["programs"][lang]["runtime"] == "unavailable":
                continue
            for run in report["runs"]:
                control = run["corpus"][lang]["control"]
                self.assertEqual(control["status"], "unknown")
                if lang == "c":
                    self.assertIn("timeout", control["execution_error"])
                    self.assertEqual(control["observed_steps"], 1)
                    self.assertEqual(control["first_failure"]["observed"], "insufficient")
                else:
                    self.assertIn("journal", control["reason"])
                    case = next(r for r in run["records"] if r["language"] == lang and r["case"] == "success")
                    checks = case["steps"][0]["checks"]
                    self.assertEqual(checks["reply"]["status"], "satisfied")
                    self.assertEqual(checks["delta"]["status"], "unknown")
                self.assertEqual(run["corpus"][lang]["duplicate-event"]["failed_traces"], 62)

    def test_disabled_cpp_tool_and_c_process_exit_do_not_leak_into_the_next_run(self):
        unavailable = self.root / "c++"
        unavailable.write_text("#!/bin/sh\nexit 127\n")
        unavailable.chmod(0o700)
        env = dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ["PATH"])
        report = self.qualify(env=env, code=3)
        self.assertEqual(report["languages"]["cpp"]["matched"], 0)
        self.assertEqual(report["languages"]["cpp"]["status"], "unknown")
        self.assertIn("unavailable", report["runs"][0]["corpus"]["cpp"]["control"]["reason"])
        if report["inputs"]["programs"]["c"]["runtime"] == "unavailable":
            self.assertEqual(report["score"], {"matched": 0, "total": 10})
            return
        self.assertEqual(report["score"], {"matched": 5, "total": 10})
        self.change("c", "#include <stdbool.h>", "#include <stdbool.h>\n#include <signal.h>")
        self.change("c", "if (state->accepted[key]", 'if (!strcmp(variant, "control")) raise(SIGTERM);\n'
                                                   "    if (state->accepted[key]")
        crashed = self.qualify(code=3)
        for run in crashed["runs"]:
            corpus = run["corpus"]["c"]
            self.assertIn("adapter exit", corpus["control"]["reason"])
            self.assertEqual(corpus["control"]["unknown_traces"], 258)
            self.assertEqual(corpus["duplicate-event"]["failed_traces"], 62)
            step = run["replays"]["c"]["duplicate-event"]["records"][0]
            self.assertEqual(step["actual"]["before"], {"stock": 3, "accepted": {}})
            self.assertEqual(step["observation"]["events_before"], [])
