"""Owner review through the installed CLI, with no executable target needed."""
from hashlib import sha256
from itertools import product
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
PY = EXAMPLES / "reserve/reserve.py"
TS = EXAMPLES / "reserve/reserve.ts"
REQUIREMENTS = EXAMPLES / "reserve/requirements.json"
SOURCE = PY.read_text()
OP = "reserve/v1/"
CLI = Path(sys.executable).with_name("contracts")


class ExpansionCLI(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def write(self, name, data):
        file = self.root / name
        file.write_text(data if isinstance(data, str) else json.dumps(data))
        return file

    def cli(self, code, *args):
        process = subprocess.run([CLI, "expand", *args], cwd=self.root, timeout=20,
                                 capture_output=True)
        self.assertEqual(process.stderr, b"")
        self.assertEqual(len(process.stdout.splitlines()), 1)
        result = json.loads(process.stdout)
        self.assertEqual(process.returncode, code, (result["status"], result.get("reason")))
        self.assertEqual(result["status"], {0: "valid", 2: "invalid", 3: "unknown", 4: "stale"}[code])
        self.assertIs(result["local"], True)
        if code != 2:
            self.assertEqual(result["method"], "bounded-expansion")
            self.assertEqual(result["scope"], "candidate-model")
            self.assertFalse(result["executed"] or result["code_checked"] or result["ci_eligible"])
            self.assertEqual(result["owner_decision"], dict(status="pending", fingerprint=result["fingerprint"]))
        return result

    def expand(self, code=0, source=PY, requirements=REQUIREMENTS, trace=None, previous=None):
        args = [source, "--requirements", requirements]
        if trace is not None:
            args.extend(["--trace", trace])
        if previous is not None:
            args.extend(["--previous", previous])
        return self.cli(code, *args)

    def test_all_states_commands_and_both_languages(self):
        # Independent inventory and transition expectations for all 48 pairs.
        expected = {}
        for a, b in product(range(3), repeat=2):
            stock = 3 - a - b
            if stock < 0:
                continue
            for key, units in product("AB", (1, 2, 4)):
                accepted = {k: v for k, v in (("A", a), ("B", b)) if v}
                after = dict(stock=stock, accepted=accepted)
                if key in accepted:
                    rule, reply = (("INV-1", "reserved") if accepted[key] == units
                                   else ("REQ-2", "conflict"))
                elif units > stock:
                    rule, reply = "REQ-3", "insufficient"
                else:
                    rule, reply = "REQ-1", "reserved"
                    after = dict(stock=stock - units, accepted={**accepted, key: units})
                expected[a, b, key, units] = (stock, after, OP + rule, reply,
                                               [key] if rule == "REQ-1" else [])
        for source in (PY, TS):
            report = self.expand(source=source)
            self.assertEqual((report["states"], report["pairs"], report["completed_traces"],
                              report["explored_steps"]), (8, 48, 258, 726))
            self.assertEqual((report["traces"], report["steps"]), (258, 726))
            self.assertFalse(report["issues"] or report["pending"])
            self.assertEqual(len(report["table"]), 48)
            rules = {r["id"]: r for r in report["rules"] if r["kind"] == "case"}
            self.assertEqual({name: r["hits"] for name, r in rules.items()},
                             {OP + "REQ-1": 324, OP + "REQ-3": 204, OP + "INV-1": 66, OP + "REQ-2": 132})
            actual = {}
            for row in report["table"]:
                before, action = row["before"], row["action"]
                accepted = before["accepted"]
                index = accepted.get("A", 0), accepted.get("B", 0), action["key"], action["units"]
                actual[index] = (before["stock"], row["after"], row["rule"], row["reply"], row["delta"])
                self.assertEqual(row["source_sha256"], sha256(source.read_bytes()).hexdigest())
                self.assertEqual(row["file"], str(source))
                rule = rules[row["rule"]]
                self.assertEqual(row["clause_revision"], rule["revision"])
                self.assertIn(rule["predicate"], source.read_text().splitlines()[row["line"] - 1])
                item = row["requirement"]
                self.assertEqual(OP + item["clause"], row["rule"])
                self.assertEqual(item["revision"], 1)
                self.assertEqual(item["text_sha256"], sha256(item["text"].encode()).hexdigest())
                self.assertTrue(item["story"].endswith("/story-intent.md"))
            self.assertEqual(actual, expected)

    def test_requested_steps_provenance_journal_and_key_switch(self):
        for trace, rule, reply, events in (
                ("A4,A1", "REQ-1", "reserved", ["A"]),
                ("A1,A1", "INV-1", "reserved", ["A"]),
                ("A1,A2", "REQ-2", "conflict", ["A"]),
                ("B2,A1,B2", "INV-1", "reserved", ["B", "A"])):
            with self.subTest(trace=trace):
                report = self.expand(trace=trace)
                steps = report["trace"]
                self.assertEqual(len(steps), len(trace.split(",")))
                if trace.startswith("A4"):
                    step = steps[0]
                    self.assertEqual((step["rule"], step["reply"], step["after"], step["delta"]),
                                     (OP + "REQ-3", "insufficient", {"stock": 3, "accepted": {}}, []))
                for index, step in enumerate(steps, 1):
                    self.assertEqual(step["step"], index)
                    self.assertEqual(step["source_sha256"], report["source_sha256"])
                    self.assertEqual(step["clause_revision"], report["inputs"]["rules"][step["rule"]])
                    self.assertTrue(step["requirement"]["text"])
                step = steps[-1]
                self.assertEqual((step["rule"], step["reply"], step["events"]), (OP + rule, reply, events))
                self.assertEqual(step["after"], {"stock": 2, "accepted": {"A": 1}} if len(events) == 1
                                 else {"stock": 0, "accepted": {"A": 1, "B": 2}})

    def test_gap_and_overlap_stop_before_inventing_a_transition(self):
        absent = "\n".join(line for line in SOURCE.splitlines() if "@case REQ-3" not in line)
        report = self.expand(3, self.write("gap.py", absent), trace="A4,A1")
        self.assertEqual(report["issues"][0]["witness"], ["A4"])
        self.assertEqual(report["pending"][0]["id"], "REQ-3")
        gap, = report["trace"]
        self.assertEqual((gap["reason"], gap["matches"]), ("no matching case", []))
        self.assertNotIn("after", gap)
        conflict = next(line for line in SOURCE.splitlines() if "@case REQ-2" in line)
        source = SOURCE.replace(conflict, conflict + "\n" + conflict.replace("REQ-2", "EXTRA"))
        report = self.expand(3, self.write("overlap.py", source), trace="A1,A2,B1")
        row = report["issues"][0]
        self.assertEqual((row["reason"], row["witness"]), ("overlapping cases", ["A1", "A2"]))
        self.assertEqual(row["matches"], [OP + "REQ-2", OP + "EXTRA"])
        self.assertEqual(len(report["trace"]), 2)
        for field in ("after", "reply", "delta", "rule"):
            self.assertNotIn(field, report["trace"][1])

    def test_distinct_first_and_later_failures_for_the_same_pair(self):
        source = SOURCE.replace("@requires initial:", "@requires start: !first || req.Key != A || req.Units != 1\n"
                                "# @requires initial:").replace("@case REQ-1:", "@case REQ-1: req.Key != A &&")
        report = self.expand(3, self.write("gap.py", source))

        def initial_a1(row):
            return row["before"]["stock"] == 3 and row["action"] == {"key": "A", "units": 1}

        self.assertEqual(len([r for r in report["table"] if initial_a1(r)]), 1)
        self.assertEqual([(r["witness"], r["reason"]) for r in report["issues"] if initial_a1(r)],
                         [(["A1"], "start: precondition false"), (["A4", "A1"], "no matching case")])

    def test_incomplete_inventory_keeps_the_derived_candidate(self):
        source = SOURCE.replace("old.Stock - req.Units && new.Units == req.Units",
                                "old.Stock - 1 && new.Units == 1")
        report = self.expand(3, self.write("shrunk.py", source), trace="A2")
        self.assertEqual((report["states"], report["pairs"], report["completed_traces"]), (4, 24, 258))
        self.assertEqual(report["trace"][0]["after"], {"stock": 2, "accepted": {"A": 1}})
        self.assertIn("missing 24 expected state/action pairs", report["reason"])
        self.assertEqual(len(report["missing_pairs"]), 24)
        self.assertIn(dict(before=dict(stock=1, accepted={"A": 2}), action=dict(key="B", units=1)),
                      report["missing_pairs"])

    def test_inaccessible_guard_and_incomplete_search(self):
        source = SOURCE.replace("old.Stock >= req.Units", "hidden >= req.Units")
        report = self.expand(3, self.write("hidden.py", source))
        rules = {r["id"]: r for r in report["rules"]}
        self.assertIn("unavailable", rules[OP + "REQ-1"]["reason"])
        self.assertIn("hidden", rules[OP + "REQ-1"]["reason"])
        self.assertIn("incomplete exploration", rules[OP + "INV-1"]["reason"])

    def test_unreachable_and_manual_review(self):
        text = SOURCE.replace("def reserve", "# @case OUT: req.Key == C => true\ndef reserve")
        report = self.expand(3, self.write("unreachable.py", text))
        out = next(r for r in report["rules"] if r["id"] == OP + "OUT")
        self.assertEqual(out["reason"], "no matching inputs")
        self.assertEqual((out["status"], out["hits"], out["domain"]["explored_steps"]), ("unknown", 0, 726))
        self.assertEqual({a["key"] for a in out["domain"]["actions"]}, {"A", "B"})
        data = json.loads(REQUIREMENTS.read_text())
        data["requirements"].append(dict(id="MANUAL", revision=7, owner="reviewer", text="Review wording."))
        report = self.expand(3, requirements=self.write("manual.json", data))
        self.assertEqual(len(report["table"]), 48)
        item, = report["pending"]
        self.assertEqual((item["id"], item["revision"], item["status"], item["owner"]),
                         ("MANUAL", 7, "pending", "reviewer"))
        data["requirements"].pop(0)
        report = self.expand(3, requirements=self.write("unbound.json", data))
        self.assertEqual(report["issues"][0]["reason"], "case has no requirement")

    def test_revision_and_decision_are_separate_from_acceptance(self):
        baseline = self.expand()
        prior = self.write("review.json", baseline)
        decision = self.write("decision.json", dict(method="owner-decision", owner="tester",
                                                     fingerprint=baseline["fingerprint"], decision="approved"))
        data = json.loads(REQUIREMENTS.read_text())
        data["requirements"][0]["text"] += " Changed."
        changed = self.write("wording.json", data)
        for previous in (prior, decision):
            self.assertEqual(self.expand(previous=previous, trace="A1")["previous"]["status"], "unchanged")
            report = self.expand(4, requirements=changed, previous=previous)
            self.assertEqual(report["current_status"], "valid")
            self.assertEqual(report["previous"]["status"], "stale")
            self.assertNotEqual(report["fingerprint"], baseline["fingerprint"])
            if previous == prior:
                self.assertEqual(report["previous"]["changed_requirements"], ["REQ-1"])
                self.assertFalse(report["previous"]["changed_rules"] or report["previous"]["implementation_changed"])

    def test_legacy_header_kind_is_checked_against_the_saved_digest(self):
        from contracts.evidence import fingerprint
        prior = self.expand()
        prior["inputs"].pop("checkpoint_slots")
        prior["fingerprint"] = fingerprint(prior["inputs"])
        text = SOURCE.replace("# @ensures other: new.Other == old.Other\n", "").replace(
            "    if key in state", "    # @assert other: new.Other == old.Other\n    if key in state", 1)
        current = self.write("moved.py", text)
        change = self.expand(4, current, previous=self.write("prior.json", prior))["previous"]
        self.assertEqual(change["changed_rules"], [OP + "other"])
        next(r for r in prior["rules"] if r["id"] == OP + "other")["predicate"] = "true"
        change = self.expand(4, current, previous=self.write("prior.json", prior))["previous"]
        self.assertEqual(change["rule_comparison"]["status"], "unknown")

    def test_previous_separates_changed_rules_and_transitive_dependents(self):
        source = SOURCE.replace("@case REQ-1:", "@case REQ-1 <- other:").replace(
            "@case INV-1:", "@ensures helper <- other: true\n# @case INV-1 <- helper:")
        prior = self.write("review.json", self.expand(source=self.write("base.py", source)))
        altered = self.write("edit.py", source.replace("new.Other == old.Other", "new.Other == old.Other + 0"))
        comparison = self.expand(4, altered, previous=prior)["previous"]
        self.assertEqual(comparison["changed_rules"], [OP + "other"])
        self.assertEqual(comparison["dependents"], [OP + "INV-1", OP + "REQ-1", OP + "helper"])

    def test_no_execution_and_independent_changes_to_body_and_rules(self):
        baseline = self.expand()
        prior = self.write("review.json", baseline)
        marker = self.root / "executed"
        text = SOURCE.split('    if key in state')[0] + '    raise RuntimeError("broken")\n'
        text += f'open({str(marker)!r}, "w").close()\n"@case FAKE: true => true"\n'
        broken = self.write("broken.py", text)
        report = self.expand(4, broken, previous=prior)
        self.assertFalse(marker.exists())
        self.assertEqual(broken.read_text(), text)
        self.assertTrue(report["previous"]["implementation_changed"])
        self.assertFalse(report["previous"]["changed_rules"])

        def behavior(result):
            return [{k: v for k, v in row.items() if k not in ("source_sha256", "file")}
                    for row in result["table"]]

        self.assertEqual(behavior(report), behavior(baseline))
        # A new meaning with the same ID is derived literally, even if wrong.
        altered = self.write("altered.py", SOURCE.replace("result.Reply == 2", "result.Reply == 1"))
        report = self.expand(4, altered, previous=prior, trace="A1,A2")
        self.assertEqual(report["trace"][1]["reply"], "reserved")
        self.assertEqual(report["previous"]["changed_rules"], [OP + "REQ-2"])
        self.assertFalse(report["previous"]["implementation_changed"])

    def test_unknown_updates_are_never_completed_by_defaults(self):
        for before, after, reason in [
                ("new.Other == old.Other", "true", "underdetermined"),
                ("effects.Count == 1 && effects.SameKey", "effects.Count == 1", "underdetermined"),
                ("result.Reply == 1", "result.Reply >= 1", "underdetermined"),
                ("result.Reply == 1", "result.Reply == 8", "unknown reply"),
                ("new.Units == req.Units", "new.Units == 0", "outside reserve"),
                ("effects.Count == 1", "effects.Count == -1", "unsupported event"),
                ("new.Other == old.Other", "false", "inconsistent"),
                ("old.Stock == 3", "old.Stock == 2", "precondition false"),
                ("old.Stock >= req.Units", "new.Stock >= req.Units", "unavailable"),
                ("old.Stock >= req.Units", "hidden >= req.Units", "unavailable"),
                ("@case REQ-1:", "@case REQ-1 <- INV-1:", "open dependencies")]:
            with self.subTest(change=after):
                source = self.write("edit.py", SOURCE.replace(before, after, 1))
                report = self.expand(3, source, trace="A1,A1")
                step, = report["trace"]
                self.assertIn(reason, step["reason"])
                self.assertNotIn("after", step)
                self.assertLess(report["explored_steps"], 726)

    def test_invalid_inputs(self):
        self.cli(2, PY)
        self.cli(2, PY, "--req", REQUIREMENTS)
        self.cli(2, PY, "--requirements", REQUIREMENTS, "--trace", "A1", "--trace", "A2")
        for trace in ("", "A1,", "A3", "C1", "A1,A1,A1,A1", "A1, B1"):
            with self.subTest(trace=trace):
                self.expand(2, trace=trace)
        bad = self.write("bad.json", '{"requirements":[],"requirements":[]}')
        self.assertIn("duplicate JSON key", self.expand(2, requirements=bad)["reason"])
        self.expand(2, previous=self.write("not-review.json", {"fingerprint": "0" * 64}))
        self.expand(2, source=EXAMPLES / "payment/payment.go")
        self.expand(2, source=self.write("ambiguous.py", SOURCE + "\ndef reserve(): pass\n"))
        for field, value in (("owner", None), ("revision", True), ("clause", "REQ-2"),
                             ("id", "REQ-2"), ("approved", True)):
            with self.subTest(field=field):
                data = json.loads(REQUIREMENTS.read_text())
                data["requirements"][0][field] = value
                self.expand(2, requirements=self.write("bad.json", data))
