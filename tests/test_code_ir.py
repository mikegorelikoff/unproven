from contextlib import chdir
from hashlib import sha256
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from contracts.code_ir import check_code
from contracts.predicate import prove
from contracts.source import LANGUAGES, parse_source
from tests import code_matrix
from tests.code_matrix import EXPECTED, GOAL, IDENTITY, clean_run, compare, controls


PAYMENT = (Path(__file__).parents[1] / "examples/payment/payment.go").read_text()


class PathTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)

    def source(self, text, language="go"):
        ext = next(ext for ext, name in LANGUAGES.items() if name == language)
        path = self.directory / ("sample" + ext)
        path.write_text(text + "\n")
        return parse_source(path)

    def assert_span(self, raw, operation):
        start, end = operation["bytes"]
        self.assertTrue(0 <= start < end <= len(raw))
        self.assertEqual(raw[start:end].decode(), operation["source"])
        self.assertEqual(raw[:start].count(b"\n") + 1, operation["line"])
        self.assertEqual(raw[:end].count(b"\n") + 1, operation["end_line"])

    def test_ten_grammars_and_changed_code_under_same_rules(self):
        profiles = {"python": "built-in int", "ruby": "Integer", "php": "native int", "go": "int64",
                    "typescript": "number", "javascript": "Number", "c": "signed int", "cpp": "signed int",
                    "java": "32-bit int", "c_sharp": "32-bit int"}
        self.assertEqual(set(IDENTITY), set(LANGUAGES.values()))
        for lang in IDENTITY:
            name = "$x" if lang == "php" else "x"
            symbol = "Identity" if lang in {"go", "c_sharp"} else "identity"
            for label, text in controls(lang).items():
                with self.subTest(lang=lang, label=label):
                    source = self.source(text.rstrip(), lang)
                    row = check_code(source, "identity")
                    self.assertEqual(row["goal"]["id"], GOAL)
                    self.assertEqual(row["goal"]["file"], str(source.path))
                    self.assertEqual(row["goal"]["function"], symbol)
                    self.assertEqual(row["source_sha256"], sha256(text.encode()).hexdigest())
                    self.assertEqual(row["status"], EXPECTED[label])
                    self.assertEqual(row["scope"], "conditional normal return")
                    self.assertEqual(row["assumptions"], [])
                    for op in row["ir"]:
                        self.assert_span(source.data, op)
                    entry = row["ir"][0]
                    self.assertEqual(entry["op"], "entry")
                    self.assertEqual(entry["signature"], entry["source"])
                    self.assertIn(symbol + "(", entry["source"])
                    self.assertEqual(row["domain"], {"x": [-10000, 10000]})
                    for key in ("x", "result"):
                        self.assertIn(profiles[lang], row["types"][key])
                    self.assertIn("no overflow", row["arithmetic"])
                    self.assertIn("excluded", row["effects"])
                    self.assertIn("standard integer", " ".join(row["trust"]))
                    if label == "branch":
                        self.assert_span(source.data, row["unresolved"])
                        self.assertIn("return 1", row["unresolved"]["source"])
                        self.assertTrue(row["reason"])
                        self.assertEqual(row["paths"], [])
                        continue
                    self.assertEqual(row["paths"], ["entry -> return"])
                    entry, ret = row["ir"]
                    self.assertEqual(ret["op"], "return")
                    self.assertLess(entry["bytes"][1], ret["bytes"][0])
                    self.assert_span(source.data, ret["expression"])
                    suffix = " + 1" if label == "mutation" else ""
                    self.assertEqual(ret["expression"]["source"], name + suffix)
                    self.assertEqual(ret["source"].removesuffix(";"), "return " + name + suffix)
                    self.assertEqual(ret["binding"], {"result": "x" + suffix})
                    if label == "mutation":
                        self.assertEqual(row["failed"], row["goal"])
                        x = row["witness"]["x"]
                        self.assertTrue(-10000 <= x <= 10000)
                        self.assertEqual(row["witness"]["result"], x + 1)
                    else:
                        self.assertEqual(row["obligations"], [row["goal"]])

    def test_unmodelled_call_and_unavailable_checkpoint(self):
        for lang, text in IDENTITY.items():
            ref = "$x" if lang == "php" else "x"
            marker = "#" if lang in {"python", "ruby"} else "//"
            point = f"{marker} @assert point: x >= 0"
            call = f"opaque({ref})"
            for case, body, expected in (
                ("call", text.replace("return " + ref, "return " + call), call),
                ("point", text.replace("return ", point + "\n    return "), point),
            ):
                with self.subTest(lang=lang, case=case):
                    source = self.source(body, lang)
                    row = check_code(source, "identity")
                    self.assertEqual(row["status"], "unknown")
                    self.assertTrue(row["reason"])
                    self.assertEqual(row["domain"], {"x": [-10000, 10000]})
                    self.assertEqual(set(row["types"]), {"x", "result"})
                    self.assertIn("no overflow", row["arithmetic"])
                    self.assertIn("excluded", row["effects"])
                    self.assert_span(source.data, row["unresolved"])
                    self.assertEqual(row["unresolved"]["source"], expected)
                    self.assertEqual(row["paths"], [])

    def test_checkpoint_spans_distinguish_comments_on_the_same_line(self):
        first = "/* @assert exact: paid.Cents == req.Cents */"
        second = "/* @assert other: paid.Cents > 0 */"
        source = self.source(PAYMENT.replace("// @assert exact: paid.Cents == req.Cents",
                                             first + " " + second))
        report = check_code(source, "receipt")
        points = [op for op in report["ir"] if op["op"] == "checkpoint"]
        self.assertEqual([(op["rule"], op["source"]) for op in points],
                         [("exact", first), ("other", second)])
        for op in points:
            self.assert_span(source.data, op)

    def test_checkpoint_spans_distinguish_lines_in_one_comment(self):
        first = "@assert exact: paid.Cents == req.Cents"
        second = "@assert other: paid.Cents > 0"
        block = f"/* Пример {first}\r\n * {first}\r\n * {second}\r\n */"
        source = self.source(PAYMENT.replace("// " + first, block))
        report = check_code(source, "receipt")
        points = [op for op in report["ir"] if op["op"] == "checkpoint"]
        self.assertEqual([op["source"] for op in points], [first, second])
        for op in points:
            self.assert_span(source.data, op)
            self.assertEqual(op["line"], source.single().rules[op["rule"]].line)

    def test_return_binding_is_computed_not_assumed(self):
        source = self.source(PAYMENT)
        report = check_code(source, "receipt")
        self.assertEqual(report["status"], "conditional")
        self.assertEqual([r["kind"] for r in report["assumptions"]], ["requires", "assert"])
        self.assertEqual([row["op"] for row in report["ir"]],
                         ["entry", "opaque-call", "checkpoint", "return"])
        self.assertEqual(report["ir"][-1]["binding"], {"result.Cents": "paid.Cents"})
        for op in report["ir"]:
            self.assert_span(source.data, op)
        start, end = report["ir"][-1]["bytes"]
        self.assertEqual(source.data[start:end], b"return paid")
        self.assertEqual(check_code(source, "once")["status"], "unknown")
        self.assertEqual(check_code(source, "exact")["status"], "unknown")
        implicit = self.source(PAYMENT.replace("receipt <- exact, returned:", "receipt <- exact:"))
        self.assertEqual(prove(implicit.single(), "receipt")["status"], "counterexample")
        self.assertEqual(check_code(implicit, "receipt")["status"], "conditional")

    def test_two_clean_runs_per_language_and_control(self):
        runs = [clean_run(), clean_run()]
        self.assertEqual(compare(runs), {"matched_pairs": 40, "expected_pairs": 40, "errors": []})
        first, second = runs
        key = first[0]["language"] + "/" + first[0]["control"]
        for malformed in ([first, second[1:]], [first[1:], second[1:]], [first + first[:1], second],
                          [first, [dict(second[0], fingerprint="changed")] + second[1:]]):
            result = compare(malformed)
            self.assertEqual((result["matched_pairs"], result["expected_pairs"]), (39, 40))
            self.assertIn(key, result["errors"][0])
        for field in ("status", "source_sha256", "method", "scope", "goal", "predicate"):
            with self.subTest(field=field):
                both = [[dict(run[0], **{field: "wrong"})] + run[1:] for run in runs]
                self.assertIn(key, compare(both)["errors"][0])
        for field, value in [("reason", True), ("unresolved", "return 12345")]:
            with self.subTest(field=field):
                both = [[dict(r, **{field: value}) if r["control"] == "branch" else r
                         for r in run] for run in runs]
                result = compare(both)
                self.assertEqual(result["matched_pairs"], 30)
                self.assertIn("go/branch", result["errors"][0])

    def test_false_positive_does_not_abort_matrix(self):
        invoke = code_matrix.cli

        def incorrect(*args):
            if args[:2] in [("check-code", "mutation.go"), ("check-code", "branch.go")]:
                return invoke("check-code", "identity.go", "--goal", "identity")
            return invoke(*args)

        with chdir(self.directory), patch.object(code_matrix, "cli", incorrect):
            rows = list(code_matrix.collect())
        self.assertEqual(len(rows), 40)
        summary = compare([rows, rows])
        self.assertEqual(summary["matched_pairs"], 38)
        self.assertEqual([msg.split(":")[0] for msg in summary["errors"]], ["go/mutation", "go/branch"])

    def test_stopped_worker_preserves_complete_records(self):
        partial = b'{"language":"go","control":"identity"}\n{"lang'
        for error in [subprocess.TimeoutExpired("worker", 90, output=partial),
                      subprocess.CalledProcessError(1, "worker", output=partial)]:
            with patch.object(subprocess, "check_output", side_effect=error):
                rows = clean_run()
            self.assertEqual(rows[0], {"language": "go", "control": "identity"})
            summary = compare([rows, []])
            self.assertEqual(summary["expected_pairs"], 40)
            self.assertIn(type(error).__name__, summary["errors"][0])
            self.assertIn("go/identity", summary["errors"][1])

    def test_tuple_is_not_an_integer(self):
        source = self.source(IDENTITY["python"].replace("return x", "return x,"), "python")
        self.assertEqual(check_code(source, "identity")["status"], "unknown")

    def test_copied_goal_under_another_id(self):
        for condition in ("x == 1", "1 == x"):
            text = (f"# @contract test/v1\n# @requires copied: {condition}\n"
                    "# @ensures goal <- copied: x == 1\ndef f(x): return x")
            source = self.source(text, "python")
            self.assertEqual(prove(source.single(), "goal")["status"], "invalid")
            self.assertEqual(check_code(source, "goal")["status"], "unknown")

    def test_changed_return_refutes_an_unchanged_formula(self):
        mutant = PAYMENT.replace("\n\treturn paid\n}\n\ntype packet",
                                 "\n\treturn Receipt{Cents: paid.Cents + 1}\n}\n\ntype packet")
        source = self.source(mutant)
        self.assertEqual(prove(source.single(), "receipt")["status"], "implied")
        report = check_code(source, "receipt")
        self.assertEqual(report["status"], "counterexample")
        self.assertTrue(report["failed"]["id"].endswith("/returned"))
        w = report["witness"]
        self.assertEqual(w["req.Cents"], w["paid.Cents"])
        self.assertNotEqual(w["req.Cents"], w["result.Cents"])

    def test_no_vacuous_or_circular_approval(self):
        for text in (
            PAYMENT.replace("req.Cents > 0", "req.Cents < 0 && req.Cents > 0"),
            PAYMENT.replace("exact: paid.Cents", "exact: result.Cents"),
            PAYMENT.replace("paid := captureOrReplay(req)", "if req.Cents < 1 { return Receipt{} }\n"
                                                               "\tpaid := captureOrReplay(req)"),
            PAYMENT.replace("// @assert exact: paid.Cents == req.Cents\n\treturn paid",
                            "return paid\n\t// @assert exact: paid.Cents == req.Cents"),
            PAYMENT.replace("Cents int64", "Cents uint64"),
        ):
            with self.subTest(text=text[700:1100]):
                result = check_code(self.source(text), "receipt")
                self.assertEqual(result["status"], "unknown")
                self.assertTrue(result["reason"])

    def test_unsupported_host_semantics(self):
        for language, text in (
            ("python", IDENTITY["python"].replace("def identity", "@decorate\ndef identity")),
            ("javascript", IDENTITY["javascript"].replace("function", "async function")),
            ("c", "#define x y\n" + IDENTITY["c"]),
            ("cpp", IDENTITY["cpp"].replace("int x", "Box x")),
            ("typescript", IDENTITY["typescript"].replace("return x", "return x * 1")),
        ):
            with self.subTest(language=language):
                self.assertEqual(check_code(self.source(text, language), "identity")["status"], "unknown")
