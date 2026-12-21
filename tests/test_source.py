from pathlib import Path
import tempfile
import unittest

from contracts.predicate import parse, prove
from contracts.source import diff, parse_source


PAY = Path(__file__).resolve().parents[1] / "examples/payment/payment.go"


class Files(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def write(self, text, file="sample.py"):
        path = self.root / file
        path.write_text(text)
        return path


class Binding(Files):
    def test_ten_grammars(self):
        sources = {
            "py": ("", "def f(x):", "  return x"),
            "rb": ("", "def f(x)", "  return x\nend"),
            "go": ("package demo\n", "func f(x int) int {", "  return x\n}"),
            "ts": ("", "export function f(x: number) {", "  return x;\n}"),
            "js": ("", "function f(x) {", "  return x;\n}"),
            "c": ("", "int f(int x) {", "  return x;\n}"),
            "cpp": ("", "int f(int x) {", "  return x;\n}"),
            "php": ("<?php\n", "function f($x) {", "  return $x;\n}"),
            "java": ("class Demo {\n", "int f(int x) {", "  return x;\n}}"),
            "cs": ("class Demo {\n", "int f(int x) {", "  return x;\n}}"),
        }
        for ext, (prelude, signature, tail) in sources.items():
            with self.subTest(ext=ext):
                marker = "#" if ext in ("py", "rb") else "//"
                text = (prelude + marker + " @contract demo/v1\n" +
                        marker + " @ensures out <- local: result == x\n" + signature +
                        "\n  " + marker + " @assert local: x >= 0\n" + tail + "\n")
                source = parse_source(self.write(text, "fixture." + ext))
                c = source.single()
                self.assertEqual(c.function, "f")
                self.assertEqual(c.id, "demo/v1")
                self.assertEqual(c.describe(c.rules["out"])["dependencies"], ["demo/v1/local"])
                self.assertIn("@assert", text.splitlines()[c.rules["local"].line - 1])

    def test_strings_ignored_and_multiple_functions_bound(self):
        source = parse_source(self.write('''" # @contract fake/v1"
# @contract valid/v1
# @requires truth: true
def first():
    return """text
    # @assert false: false
    """
# @contract second/v1
# @requires truth: true
def second():
    return None
'''))
        self.assertEqual([c.function for c in source.contracts], ["first", "second"])
        self.assertEqual(len(source.contracts[0].rules), 1)
        go = PAY.read_text().replace('var variant string', 'var variant = `// @contract forged/v1`')
        self.assertEqual(parse_source(self.write(go, "fake.go")).single().id, "payment.accept/v1")

    def test_reject_invalid_attachments(self):
        for text in [
            "# @contract a/v1\n# @requires r: true\nx=1\ndef f(): pass",
            "x=1 # @contract a/v1\n# @requires r: true\ndef f(): pass",
            "# @contract a/v1\n# @requires r: true\n\ndef f(): pass",
            "# @contract a/v1\n# @assert r: true\ndef f(): pass",
            "# @requires r: true\ndef f(): pass",
            "# @contract a/v1\ndef f(): pass",
            "# @contract a/v1\n# @requires r: true\ndef f():\n    def g():\n        # @assert bad: false\n        pass",
            "# @contract a/v1\n# @requires r: true\ndef f():\n    # @ensures bad: false\n    pass",
            "# @contract a/v1\n# @requires r: true\ndef f(): pass\n# @assert orphan: true",
            "# @contract a/v1\n# @requires r: true\ndef f(): pass\n# @contract a/v1\n# @requires r: true\ndef g(): pass",
        ]:
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, r"sample.py:\d+"):
                parse_source(self.write(text))

    def test_duplicates_unknown_cycles_and_malformed(self):
        for rules in ["@requires a: true\n# @ensures a: false",
                      "@ensures a <- b: true", "@ensures a <- b: true\n# @ensures b <- a: true",
                      "@ensures a <- a: true", "@requires x", "@requires a: true == 1",
                      "@requires a: x && x > 1", "@ensures x: y + 1", "@ensures x: f(1)"]:
            with self.subTest(rules=rules), self.assertRaisesRegex(ValueError, r"sample.py:\d+"):
                parse_source(self.write(f"# @contract a/v1\n# {rules}\ndef f(): pass"))

    def test_moving_a_checkpoint_across_a_go_call_changes_its_binding(self):
        raw = PAY.read_text()
        call = "\tpaid := captureOrReplay(req)\n"
        marker = "\t// @assert exact: paid.Cents == req.Cents\n"
        before = parse_source(PAY)
        shifted = parse_source(self.write(raw.replace(marker, "\n" + marker), "gap.go"))
        moved = parse_source(self.write(raw.replace(call + marker, marker + call), "moved.go"))
        goal = "payment.accept/v1/exact"
        self.assertIn(goal, diff(before, shifted)["relocated"])
        self.assertFalse(diff(before, shifted)["changed_rules"])
        result = diff(before, moved)
        self.assertFalse(result["implementation_changed"])
        self.assertEqual(list(result["changed_rules"]), [goal])
        self.assertEqual(result["dependents"], ["payment.accept/v1/receipt"])
        change = result["changed_rules"][goal]
        self.assertNotEqual(change["before"]["point"], change["after"]["point"])

    def test_parentheses_inside_an_earlier_go_call_are_only_code_changes(self):
        raw = PAY.read_text().replace("captureOrReplay(req)", "captureOrReplay((req))")
        result = diff(parse_source(PAY), parse_source(self.write(raw, "parentheses.go")))
        self.assertTrue(result["implementation_changed"])
        self.assertEqual(result["changed_rules"], {})
        self.assertFalse(result["dependents"])

    def test_leading_python_assertion_uses_tab_stops_inside_a_method(self):
        raw = ("class Service:\n    # @contract op/v1\n    def f(self):\n"
               "        # @assert seen: true\n        return 2\n")
        original = parse_source(self.write(raw))
        tab = parse_source(self.write(raw.replace("        #", "   \t#")))
        self.assertEqual(diff(original, tab)["changed_rules"], {})

    def test_trailing_single_line_branch_and_after_branch_are_distinct(self):
        raw = ("# @contract op/v1\ndef f(flag):\n"
               "    if flag: work()  # @assert seen: true\n    return 1\n")
        before = parse_source(self.write(raw))
        after = parse_source(self.write(raw.replace("  # @assert", "\n    # @assert")))
        result = diff(before, after)
        self.assertFalse(result["implementation_changed"])
        self.assertEqual(list(result["changed_rules"]), ["op/v1/seen"])

    def test_same_method_in_another_class_changes_the_bound_symbol(self):
        def sample(owner):
            return "".join(f"class {name}:\n"
                           + ("    # @contract op/v1\n" if name == owner else "")
                           + "    def f(self):\n"
                           + ("        # @assert seen: true\n" if name == owner else "")
                           + "        return 2\n" for name in "AB")
        a, b = [parse_source(self.write(sample(name))) for name in "AB"]
        result = diff(a, b)
        self.assertFalse(result["implementation_changed"])
        change = result["changed_rules"]["op/v1/seen"]
        self.assertEqual([change[side]["scope"][0][1] for side in ("before", "after")], ["A", "B"])
        duplicate = parse_source(self.write(sample("B").replace("class B:", "class A:")))
        with self.assertRaisesRegex(ValueError, "ambiguous function f"):
            diff(duplicate, b)

    def test_receiver_type_binds_a_go_method(self):
        def method(receiver):
            raw = (f"package example\n// @contract op/v1\nfunc ({receiver}) F() int {{\n"
                   "    // @assert point: true\n    return 3\n}\n")
            return parse_source(self.write(raw, "unit.go"))
        self.assertEqual(list(diff(method("a A"), method("a B"))["changed_rules"]), ["op/v1/point"])
        self.assertFalse(diff(method("a A"), method("b A"))["changed_rules"])

    def test_transitive_invalidation(self):
        text = PAY.read_text().replace("// @ensures returned:",
                                      "// @ensures total <- receipt: true\n// @ensures returned:")
        before = parse_source(self.write(text, "before.go"))
        after = parse_source(self.write(text.replace("paid.Cents == req.Cents", "true"), "after.go"))
        result = diff(before, after)
        self.assertEqual(list(result["changed_rules"]), ["payment.accept/v1/exact"])
        self.assertEqual(result["dependents"], ["payment.accept/v1/receipt", "payment.accept/v1/total"])

    def test_assert_in_parameters_is_not_inside_body(self):
        for name, tail in [("sample.py", "):\n    return x"), ("sample.rb", ")\n    return x\nend")]:
            text = "# @contract demo/v1\ndef f(\n    # @assert local: true\n    x\n" + tail
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "orphan"):
                parse_source(self.write(text, name))
            valid = text.replace("    # @assert local: true\n", "").replace(
                "    return x", "    # @assert local: true\n    return x")
            self.assertIn("local", parse_source(self.write(valid, name)).single().rules)

    def test_implicit_precondition_and_independent_implementation_change(self):
        text = ("# @contract test/v1\n# @requires pre: x > 0\n# @ensures goal: result == x\n"
                "def f(x):\n    if x:\n        x = 1\n    return x\n")
        original = parse_source(self.write(text))
        rule = text.replace("x > 0", "x >= 0")
        change = diff(original, parse_source(self.write(rule)))
        self.assertEqual(change["dependents"], ["test/v1/goal"])
        self.assertTrue(change["source_changed"])
        self.assertFalse(change["implementation_changed"])
        shifted = rule.replace("    return x", "        return x")
        change = diff(original, parse_source(self.write(shifted)))
        self.assertIn("test/v1/pre", change["changed_rules"])
        self.assertTrue(change["implementation_changed"])


class Predicates(Files):
    def test_safe_subset(self):
        self.assertTrue(parse("!(1 + 2 < 2) && -x >= -2").evaluate({"x": 1}))
        for expression in ["", "x * 2", "x; y", "x = 2", "x(1)", "a[0]", "x == null.y()",
                           "01 == 1", "9007199254740992 == 0", "true &&", "'string'", "(",
                           "__import__('os').system('x')", "1 + " * 200 + "1"]:
            with self.subTest(expression=expression), self.assertRaises(ValueError):
                parse(expression)

    def test_assumptions_and_witness(self):
        contract = parse_source(PAY).single()
        result = prove(contract, "receipt", ["exact"])
        self.assertEqual(result["scope"], "formulas")
        self.assertEqual(result["status"], "counterexample")
        witness = result["witness"]
        self.assertTrue(contract.rules["exact"].expr.evaluate(witness))
        self.assertFalse(contract.rules["receipt"].expr.evaluate(witness))
        self.assertEqual(prove(contract, "receipt")["status"], "implied")
        with self.assertRaises(ValueError):
            prove(contract, "exact", ["receipt"])

    def test_inconsistent_and_omitted_dependencies(self):
        contract = parse_source(self.write('''# @contract test/v1
# @requires yes: flag
# @requires no: !flag
# @ensures goal <- yes, no: flag
def f(): pass
''')).single()
        self.assertEqual(prove(contract, "goal")["status"], "invalid")
        self.assertEqual(prove(contract, "goal", ["yes"])["status"], "unknown")
