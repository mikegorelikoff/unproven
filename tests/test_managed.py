"""Public managed qualification. Exercise every installed runtime, including failure paths."""
from copy import deepcopy
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from contracts.evidence import runtime_identity

EXAMPLES = Path(__file__).resolve().parents[1] / "examples/reserve"
CLI = Path(sys.executable).with_name("contracts")
TOOLS = {"go": (["go", "version"],), "java": (["java", "--version"], ["javac", "-version"]),
         "c_sharp": (["dotnet", "--version"],)}
BOUNDARIES = {
    "java": {"pending_at_return": True, "completed": True,
             "error": "IllegalStateException", "message": "late failure"},
    "c_sharp": {"phase_at_request": "WaitingForActivation", "completed": True,
                "same_token": True, "terminal": "Canceled"},
    "go": {"cancelled_before_write": True, "events": ["A"], "completed": True},
}


def unavailable(lang, reason):
    """Recognize missing toolchains, never turn an arbitrary compile error into a skip."""
    try:
        releases = [subprocess.check_output(cmd, stderr=subprocess.STDOUT, text=True, timeout=10)
                    for cmd in TOOLS[lang]]
    except (OSError, subprocess.SubprocessError):
        return "runtime unavailable" in reason
    if lang == "java":
        versions = [int(m.group()) for release in releases if (m := re.search(r"\d+", release))]
        return any(v < 17 for v in versions) and (
            "adapter build failed" in reason or "UnsupportedClassVersionError" in reason)
    if lang == "c_sharp":
        return any(marker in reason for marker in (
            "NETSDK1045", "NETSDK1127", "NU1100", "You must install or update .NET"))
    return False


class ManagedQualification(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name)
        for file in ("reserve.java", "reserve.cs", "reserve.go", "reserve.py", "requirements.json"):
            shutil.copyfile(EXAMPLES / file, cls.root / file)
        cls.report = cls.invoke((0, 3))
        boundaries = cls.report["runs"][0]["boundaries"]
        cls.available = {lang for lang in TOOLS if not unavailable(lang, boundaries[lang]["reason"] or "")}

    @classmethod
    def invoke(cls, code, *extra, go="reserve.go", env=None, java="reserve.java", cs="reserve.cs"):
        command = [CLI, "qualify", "reserve.py", "--requirements", "requirements.json",
                   "--group", "managed", "--java", java, "--c-sharp", cs, "--go", go]
        proc = subprocess.run([*command, *extra], cwd=cls.root, env=env,
                              capture_output=True, timeout=240)
        if proc.returncode not in (code if isinstance(code, tuple) else (code,)) or proc.stderr:
            raise AssertionError((proc.returncode, proc.stderr[:512], proc.stdout[:512]))
        report = json.loads(proc.stdout)
        if (proc.returncode == 0) != (report["status"] == "valid"):
            raise AssertionError((proc.returncode, report["status"]))
        return report

    def test_two_runs_and_both_replays(self):
        report = self.report
        self.assertEqual(report["score"], {"matched": 5 * len(self.available), "total": 15})
        self.assertEqual(report["status"], "valid" if len(self.available) == 3 else "unknown")
        self.assertFalse(report["ci_eligible"] or report["code_checked"])
        self.assertEqual(report["owner_decision"]["status"], "pending")
        self.assertEqual(len({run["run"] for run in report["runs"]}), 2)
        processes = set()
        for run in report["runs"]:
            self.assertEqual(len(run["records"]), 15)
            for lang in TOOLS:
                with self.subTest(lang=lang, run=run["run"]):
                    result = report["languages"][lang]
                    boundary = run["boundaries"][lang]
                    corpus = run["corpus"][lang]
                    rows = {r["case"]: r for r in run["records"] if r["language"] == lang}
                    if lang not in self.available:
                        self.assertEqual((result["status"], result["matched"]), ("unknown", 0))
                        self.assertEqual(result["reproduced"]["matched"], 0)
                        self.assertEqual(boundary["status"], "unknown")
                        self.assertIsNone(boundary["observation"])
                        self.assertTrue(unavailable(lang, boundary["reason"]))
                        self.assertTrue(all(c["observed_steps"] == 0 for c in corpus.values()))
                        self.assertEqual({r["status"] for r in rows.values()}, {"unknown"})
                        continue
                    self.assertEqual(result["status"], "valid", result["errors"])
                    self.assertEqual((result["matched"], result["reproduced"]["matched"]), (5, 2))
                    self.assertEqual({name: row["status"] for name, row in rows.items()},
                                     {"success": "satisfied", "domain-error": "satisfied",
                                      "replay": "satisfied", "effect": "violated",
                                      "missing-observation": "unknown"})
                    self.assertEqual(boundary["status"], "satisfied")
                    self.assertEqual(boundary["observation"]["value"], BOUNDARIES[lang])
                    processes.add(boundary["run"])
                    for probe in run["profiles"]:
                        observed = probe["results"][lang]
                        self.assertEqual(observed["observation"]["value"], probe["input"])
                        processes.add(observed["run"])
                    for variant, count in (("control", 0), ("duplicate-event", 62),
                                           ("ignore-conflict", 116), ("missing-journal", 0)):
                        summary = corpus[variant]
                        self.assertEqual(summary["reference"], report["reference"])
                        self.assertEqual((summary["traces"], summary["observed_steps"]), (258, 726))
                        self.assertEqual(summary["failed_traces"], count)
                        self.assertEqual(summary["checkpoint"]["checked"], 726)
                        self.assertEqual(summary["checkpoint"]["status"], "satisfied")
                        processes.add(summary["run"])
                    self.assertEqual(corpus["missing-journal"]["unknown_traces"], 258)
                    for variant, units, rule, expected, actual in (
                        ("duplicate-event", 1, "INV-1", [], ["A"]),
                        ("ignore-conflict", 2, "REQ-2", "conflict", "reserved"),
                    ):
                        replay = run["replays"][lang][variant]
                        processes.add(replay["run"])
                        self.assertTrue(replay["credited"])
                        for source in (corpus[variant], replay):
                            failure = source["first_failure"]
                            self.assertEqual(failure["steps"], [{"key": "A", "units": 1},
                                                                {"key": "A", "units": units}])
                            self.assertEqual((failure["id"], failure["cause"], failure["step"]),
                                             ("reserve/v1/" + rule, variant, 2))
                            self.assertEqual((failure["expected"], failure["observed"]), (expected, actual))
        self.assertEqual(len(processes), len(self.available) * 2 * (1 + 3 + 4 + 2))

    def test_lost_pair_or_unconfirmed_terminal_state(self):
        path = self.root / "damaged.json"
        for lang in self.available:
            for change in ("missing", "method", "scope", "wrong-twice", "barrier", "point"):
                with self.subTest(lang=lang, change=change):
                    runs = deepcopy(self.report["runs"])
                    rows = runs[1]["records"]
                    target = next(row for row in rows if row["language"] == lang and row["case"] == "success")
                    if change == "missing":
                        rows.remove(target)
                    elif change == "barrier":
                        runs[1]["boundaries"][lang]["observation"]["value"]["completed"] = False
                    elif change == "point":
                        target["steps"][0]["observation"]["points"].clear()
                    elif change == "wrong-twice":
                        for run in runs:
                            next(r for r in run["records"] if r["language"] == lang and
                                 r["case"] == "success")["status"] = "violated"
                    else:
                        target[change] = "code-ir"
                    path.write_text(json.dumps(dict(self.report, runs=runs)))
                    checked = self.invoke(3, "--check", path)
                    self.assertEqual(checked["languages"][lang]["status"], "unknown")
                    self.assertEqual(checked["score"], {"matched": 5 * len(self.available) -
                                                        (0 if change == "barrier" else 1), "total": 15})
                    if change == "barrier":
                        self.assertIn("boundary", str(checked["languages"][lang]["errors"]))
                        record = checked["runs"][1]["boundaries"][lang]
                        self.assertEqual(record["status"], "unknown")
                        self.assertTrue(record["reason"])

    def test_changed_implementation_and_weaker_rule(self):
        saved = self.root / "original.json"
        saved.write_text(json.dumps(self.report))
        body = (self.root / "reserve.go").read_text()
        for old, new, implementation, rules in (
            ("s.stock -= units", "s.stock -= 1", True, []),
            ("new.Other == old.Other", "new.Other >= old.Other", False, ["reserve/v1/other"]),
        ):
            changed = self.root / "changed.go"
            changed.write_text(body.replace(old, new))
            stale = self.invoke(4, "--check", saved, go=changed)
            self.assertEqual(stale["status"], "stale")
            self.assertEqual(stale["changes"]["go"]["changed_rules"], rules)
            self.assertIs(stale["changes"]["go"]["implementation_changed"], implementation)

    def test_disabled_runtime_retains_denominator(self):
        for lang in self.available or {"go"}:
            with self.subTest(lang=lang):
                folder = self.root / f"unavailable-{lang}"
                folder.mkdir()
                tool = folder / TOOLS[lang][0][0]
                tool.write_text("#!/bin/sh\nexit 1\n")
                tool.chmod(0o700)
                env = dict(os.environ, PATH=str(folder) + os.pathsep + os.environ["PATH"])
                report = self.invoke(3, env=env)
                self.assertEqual(report["score"], {"matched": 5 * len(self.available - {lang}), "total": 15})
                self.assertEqual(report["languages"][lang]["status"], "unknown")
                self.assertIn("unavailable", report["runs"][0]["boundaries"][lang]["reason"])

    def test_worker_without_completion_signal(self):
        body = (self.root / "reserve.go").read_text()
        changed = self.root / "lost-signal.go"
        changed.write_text(body.replace("defer close(done)", "// worker never confirms completion"))
        report = self.invoke(3, go=changed)
        self.assertEqual(report["languages"]["go"]["status"], "unknown")
        for run in report["runs"]:
            boundary = run["boundaries"]["go"]
            self.assertEqual(boundary["status"], "unknown")
            self.assertIsNone(boundary["observation"])
            if "go" in self.available:
                self.assertRegex(boundary["reason"], "adapter (exit|timeout)")
                self.assertEqual(run["corpus"]["go"]["control"]["status"], "satisfied")
            else:
                self.assertIn("unavailable", boundary["reason"])

    def test_truncated_control_journal_preserves_reply_and_later_observations(self):
        for extension, marker, change in (
            ("go", "if held, ok := s.accepted[key]; ok {", 'if variant == "control" { s.events = []string{} }'),
            ("java", "if (held != null) {", 'if (variant.equals("control")) state.events.clear();'),
            ("cs", "out int held))\n        {", 'if (variant == "control") state.Events.Clear();'),
        ):
            body = (self.root / f"reserve.{extension}").read_text()
            self.assertIn(marker, body)
            (self.root / f"broken.{extension}").write_text(body.replace(marker, marker + "\n" + change))
        report = self.invoke(3, go="broken.go", java="broken.java", cs="broken.cs")
        for run in report["runs"]:
            for lang in self.available:
                self.assertEqual(report["languages"][lang]["status"], "unknown")
                self.assertEqual(run["corpus"][lang]["control"]["observed_steps"], 726)
                step = next(r["steps"][1] for r in run["records"]
                            if r["language"] == lang and r["case"] == "replay")
                self.assertEqual(step["checks"]["reply"]["status"], "satisfied")
                self.assertEqual(step["checks"]["delta"]["status"], "unknown")
                self.assertIn("broken journal prefix", step["checks"]["delta"]["reason"])

    def test_crash_timeout_and_missing_control_journal(self):
        body = (self.root / "reserve.go").read_text()
        body = body.replace('"os"', '"os"\n"time"')
        body = body.replace('case "profile/v1":', 'case "profile/v1":\nos.Exit(17)')
        body = body.replace('case "boundary/v1":', 'case "boundary/v1":\ntime.Sleep(5 * time.Second)')
        body = body.replace('if trace.Variant != "missing-journal" {',
                            'if trace.Variant != "control" && trace.Variant != "missing-journal" {')
        changed = self.root / "damaged.go"
        changed.write_text(body)
        report = self.invoke(3, "--timeout-ms", "1000", go=changed)
        self.assertEqual(report["languages"]["go"]["status"], "unknown")
        for run in report["runs"]:
            if "go" not in self.available:
                self.assertIn("unavailable", run["boundaries"]["go"]["reason"])
                continue
            self.assertIn("timeout", run["boundaries"]["go"]["reason"])
            self.assertIn("exit 17", run["profiles"][0]["results"]["go"]["reason"])
            control = run["corpus"]["go"]["control"]
            self.assertIn("journal", control["reason"])
            self.assertEqual(control["unknown_traces"], 258)

    def test_sorted_results_do_not_spread_runtime_errors(self):
        path = self.root / "sorted.json"
        path.write_text(json.dumps(self.report, sort_keys=True))
        checked = self.invoke((0, 3), "--check", path)
        self.assertEqual(checked["languages"], self.report["languages"])
        self.assertEqual(checked["runs"], self.report["runs"])

    def test_raw_loss_updates_saved_verdict(self):
        path = self.root / "missing-field.json"
        for lang in self.available:
            for field in ("reply", "facts", "points", "profile", "packet"):
                with self.subTest(field=field, lang=lang):
                    saved = deepcopy(self.report)
                    run = saved["runs"][1]
                    if field == "packet":
                        del run["profiles"][0]["results"][lang]["observation"]
                    elif field == "profile":
                        del run["profiles"][0]["results"][lang]["observation"]["value"]["wide"]
                    else:
                        case = next(r for r in run["records"] if r["language"] == lang and r["case"] == "success")
                        del case["steps"][0]["observation"][field]
                    path.write_text(json.dumps(saved))
                    checked = self.invoke(3, "--check", path)
                    run = checked["runs"][1]
                    if field in ("profile", "packet"):
                        result = run["profiles"][0]["results"][lang]
                    else:
                        result = next(r for r in run["records"] if r["language"] == lang and r["case"] == "success")
                        if field in ("reply", "facts"):
                            check = result["steps"][0]["checks"]["reply" if field=="reply" else "after"]
                            self.assertEqual(check["status"], "unknown")
                    self.assertEqual(result["status"], "unknown")
                    self.assertTrue(result["reason"])
                    for other in self.available - {lang}:
                        self.assertEqual(checked["languages"][other]["status"], "valid")

    def test_missing_entry_outside_saved_cases(self):
        path = self.root / "missing-entry.json"
        for lang in self.available:
            report = deepcopy(self.report)
            control = report["runs"][1]["corpus"][lang]["control"]
            self.assertEqual(len(control["entry_points"]), 726)
            control["entry_points"][-1] = None
            path.write_text(json.dumps(report))
            checked = self.invoke(3, "--check", path)
            self.assertEqual(checked["languages"][lang]["status"], "unknown")
            point = checked["runs"][1]["corpus"][lang]["control"]["checkpoint"]
            self.assertEqual(point["status"], "unknown")
            self.assertEqual(point["checked"], 725)

    @unittest.skipUnless(shutil.which("go"), "Go required")
    def test_edited_summary_cannot_hide_third_step(self):
        program = self.root / "strong.go"
        program.write_text((self.root / "reserve.go").read_text().replace("point.Stock >= 0", "point.Stock > 0"))
        report = self.invoke(3, go=program)
        for run in report["runs"]:
            for replay in run["replays"]["go"].values():
                replay["credited"] = True
            for corpus in run["corpus"]["go"].values():
                point = corpus["checkpoint"]
                self.assertEqual(point["status"], "violated")
                self.assertGreater(point["checked"], 2)
                point.update(status="satisfied", checked=726, reason=None)
        path = self.root / "edited-summary.json"
        path.write_text(json.dumps(report))
        checked = self.invoke(3, "--check", path, go=program)
        self.assertEqual(checked["languages"]["go"]["status"], "unknown")
        self.assertEqual(checked["languages"]["go"]["reproduced"]["matched"], 0)
        self.assertEqual(checked["runs"][0]["corpus"]["go"]["control"]["checkpoint"]["status"], "violated")

    def test_sdk_probe_uses_isolated_build_environment(self):
        with tempfile.TemporaryDirectory() as tmp:
            tool = Path(tmp) / "dotnet"
            # A local test double only checks selection, never qualification of C#.
            tool.write_text('#!/bin/sh\nif [ -n "$CUSTOM_SDK" ] || [ "$HOME" != "$PWD" ] || '
                            '[ "$DOTNET_CLI_HOME" != "$PWD" ]; then echo unexpected; else echo isolated; fi\n')
            tool.chmod(0o700)
            with patch.dict(os.environ, PATH=tmp, CUSTOM_SDK="caller"):
                first = runtime_identity("c_sharp")
                self.assertNotEqual(first, "unavailable")
                with patch.dict(os.environ, CUSTOM_SDK="", HOME=os.getcwd(), DOTNET_CLI_HOME=os.getcwd()):
                    self.assertEqual(first, runtime_identity("c_sharp"))
