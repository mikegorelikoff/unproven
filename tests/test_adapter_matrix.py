"""Cross-language checks at the installed CLI boundary."""
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from adapter_matrix import EXAMPLES, FILES, GROUPS, collect, run, summarize
from contracts.checkpoints import instrument
from contracts.compare import _program
from contracts.runners import adapters
from contracts.source import parse_source


class AdapterMatrix(unittest.TestCase):
    @unittest.skipUnless(shutil.which("cc"), "requires a C compiler")
    def test_native_build_and_identity_share_dependency_environment(self):
        source = parse_source(EXAMPLES / "reserve.c")
        # This pkg-config reports success only if the caller's private path leaks in.
        with tempfile.TemporaryDirectory() as temp:
            tool = Path(temp) / "pkg-config"
            tool.write_text('#!/bin/sh\ntest -n "$PKG_CONFIG_PATH"\n')
            tool.chmod(0o700)
            path = temp + os.pathsep + os.environ["PATH"]
            with patch.dict(os.environ, PATH=path, PKG_CONFIG_PATH=temp):
                programs = {"c": _program(source, "c")}
                self.assertEqual(programs["c"]["runtime"], "unavailable")
                with adapters({"c": source}, programs) as bound:
                    self.assertIn("pkg-config or json-c", bound["c"].error)

    def test_instrumented_fixtures_parse_even_without_runtime(self):
        # Grammar checks exercise the injected observer even on hosts without a compiler.
        for lang in GROUPS["dynamic"] + GROUPS["managed"]:
            with self.subTest(lang=lang):
                path = EXAMPLES / ("reserve." + FILES[lang])
                source = parse_source(path)
                emitted = instrument(source)
                self.assertNotEqual(source.data, emitted)
                transformed = parse_source(path, data=emitted)
                self.assertEqual(transformed.single().function, "reserve")
                self.assertIn(b"point.Stock", emitted)

    def test_one_denominator_and_reference_across_all_groups(self):
        report = collect("all")
        compact = summarize(report)
        self.assertEqual(len(report["runs"]), 2)
        self.assertEqual(compact["owner_decision"], "pending")
        self.assertEqual(set(compact["languages"]), set(FILES))
        pairs = {(pair["language"], pair["case"]) for pair in report["pairs"]}
        self.assertEqual(len(pairs), 50)
        self.assertEqual(compact["score"]["total"], 50)
        self.assertEqual(compact["score"]["matched"], sum(not p["errors"] for p in report["pairs"]))
        self.assertEqual(compact["status"], "valid" if compact["score"]["matched"] == 50 else "unknown")
        for lang, result in compact["languages"].items():
            with self.subTest(lang=lang):
                self.assertEqual(result["total"], 5)
                for attempt in report["runs"]:
                    control = attempt["corpus"][lang]["control"]
                    self.assertEqual(control["reference"], compact["reference"])
                    if result["status"] == "unknown":
                        self.assertTrue(result["reason"])
                        self.assertEqual(result["matched"], 0)
                        self.assertIsNotNone(control["execution_error"])
                        continue
                    self.assertEqual(result["matched"], 5)
                    self.assertEqual(control["observed_steps"], 726)
                    if lang not in GROUPS["base"]:
                        self.assertEqual(result["both_runs"]["checkpoint"]["checked"], 726)
                        self.assertEqual(result["reproduced"], {"matched": 2, "total": 2})

    @unittest.skipUnless(shutil.which("node"), "requires Node.js")
    def test_false_entry_assertion_blocks_a_correct_transition(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            for lang in GROUPS["dynamic"]:
                name = "reserve." + FILES[lang]
                shutil.copyfile(EXAMPLES / name, folder / name)
            shutil.copyfile(EXAMPLES / "reserve.py", folder / "reference.py")
            shutil.copyfile(EXAMPLES / "requirements.json", folder / "requirements.json")
            program = folder / "reserve.js"
            program.write_text(program.read_text().replace("point.Stock >= 0", "point.Stock > 3"))
            raw = folder / "result.json"
            original = run("dynamic", folder, raw)
            self.assertEqual(original["status"], "unknown")
            self.assertEqual(original["languages"]["javascript"]["matched"], 0)
            for attempt in original["runs"]:
                control = attempt["corpus"]["javascript"]["control"]
                self.assertEqual(control["failed_traces"], 0)
                self.assertEqual(control["checkpoint"]["status"], "violated")
                self.assertEqual(control["checkpoint"]["checked"], 1)
                # The stored summary alone cannot turn a false assertion into evidence.
                control["checkpoint"].update(status="satisfied", checked=726, reason=None)
            raw.write_text(json.dumps(original))
            checked = run("dynamic", folder, folder / "checked.json", "--check", raw)
            self.assertEqual(checked["languages"]["javascript"]["matched"], 0)
            self.assertEqual(checked["languages"]["javascript"]["reproduced"]["matched"], 0)
