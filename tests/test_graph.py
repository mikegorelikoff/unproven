"""Verify the finite model independently of the programs that produced the tables."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from contracts import cli, graph
from contracts.graph_rules import check

ROOT = Path(__file__).resolve().parents[1]
TABLE = ROOT / "examples/reserve/graph.json"
SAMPLES = ROOT / "examples/reserve"


class Graph(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.path = self.root / "table.json"
        self.data = json.loads(TABLE.read_bytes())

    def call(self, data=None, *, controls=False, previous=None):
        value = self.data if data is None else data
        self.path.write_bytes(value if isinstance(value, bytes) else json.dumps(value).encode())
        argv = ["graph", str(self.path)]
        if controls:
            argv.append("--controls")
        if previous is not None:
            saved = self.root / "archive.json"
            saved.write_text(json.dumps(previous))
            argv += ["--check", str(saved)]
        result = cli.dispatch(cli.arguments(argv))
        self.assertEqual(result["subject"], "graph")
        self.assertEqual(result["method"], "finite-graph")
        self.assertFalse(result["executed"] or result["code_checked"] or result["ci_eligible"])
        return dict(result, command="graph", local=True)

    def test_exact_domain_and_reordered_rows(self):
        self.data["transitions"].reverse()
        self.data["initial"] = [0, 0]
        report = self.call()
        self.assertEqual(report["status"], "satisfied")
        self.assertEqual(report["coverage"], dict(states=8, transitions=48, matched=48,
                         per_rule={"REQ-1": 10, "REQ-2": 20, "REQ-3": 8, "INV-1": 10}))
        self.assertTrue(self.call(previous=report)["audited"])
        self.assertEqual(self.call(dict(self.data, revision=2))["status"], "stale")
        self.assertEqual(self.call(dict(self.data, initial=[1, 0]))["status"], "unknown")

    def test_bad_edge_sets_never_pass(self):
        rows = self.data["transitions"]
        extra = dict(rows[0], action=dict(key="C", units=1))
        hidden = dict(rows[0], before=[2, 2])
        for edges, reason in ((rows[:-1], "missing edge"), (rows+[extra], "extra edge"),
                              (rows+[hidden], "extra edge"), (rows[:-1]+[rows[0]], "duplicate edge"),
                              ([dict(rows[0], after=[2, 2])] + rows[1:], "destination outside graph")):
            with self.subTest(reason=reason):
                result = self.call(dict(self.data, transitions=edges))
                self.assertEqual(result["status"], "unknown")
                self.assertEqual(result["reason"], reason)
                if reason == "missing edge":
                    self.assertEqual(result["trace"], ["A2", "B1", "B4"])

    def test_every_transition_is_required_and_every_label_checked(self):
        for index, edge in enumerate(self.data["transitions"]):
            table = deepcopy(self.data)
            table["transitions"].pop(index)
            self.assertEqual(self.call(table)["reason"], "missing edge")
            for field, value in (("rule", "wrong"), ("available", 9), ("emitted", ["B", "A"]),
                                 ("after", [0, 1] if edge["after"] != [0, 1] else [0, 0]),
                                 ("reply", "different")):
                table = deepcopy(self.data)
                table["transitions"][index][field] = value
                result = self.call(table)
                self.assertEqual((result["status"], result["field"]), ("violated", field))
                self.assertEqual(result["obligation"], edge["rule"])
                self.assertEqual(result["expected"], edge[field])
                self.assertEqual(result["actual"], value)

    def test_shortest_counterexample_kept_with_unrelated_gap(self):
        rows = self.data["transitions"]
        for row in rows:
            if row["rule"] == "INV-1":
                row["emitted"] = [row["action"]["key"]]
        rows.reverse()
        result = self.call()
        self.assertEqual(result["trace"], ["A1", "A1"])
        self.assertEqual((result["expected"], result["actual"]), ([], ["A"]))
        rows.pop(0)
        result = self.call()
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["counterexamples"][0]["trace"], ["A1", "A1"])

    def test_malformed_row_does_not_hide_an_independent_failure(self):
        rows = self.data["transitions"]
        next(r for r in rows if r["before"] == [1, 0] and r["rule"] == "INV-1")["emitted"] = ["A"]
        next(r for r in rows if r["action"] == dict(key="B", units=4))["emitted"] = None
        result = self.call()
        self.assertEqual(result["status"], "unknown")
        self.assertIn("invalid event delta", result["reason"])
        self.assertEqual(result["counterexamples"][0]["trace"], ["A1", "A1"])

    def test_witness_uses_only_available_matching_steps(self):
        rows = self.data["transitions"]
        next(r for r in rows if r["before"] == [1, 1] and r["action"] == dict(key="A", units=1)
             )["emitted"] = ["A"]
        for key in ("A", "B"):
            rows.remove(next(r for r in rows if r["before"] == [0, 0] and r["action"] == dict(key=key, units=1)))
            result = self.call()
            self.assertEqual(result["status"], "unknown")
            traces = [r["trace"] for r in result["counterexamples"]]
            self.assertEqual(traces, [["B1", "A1", "A1"]] if key == "A" else [])

    def test_unavailable_effect_and_nonportable_json(self):
        row = next(edge for edge in self.data["transitions"] if edge["rule"] == "INV-1")
        self.assertEqual(row.pop("emitted"), [])
        self.assertEqual(self.call()["field"], "emitted")
        for value in (None, {}, "", [1]):
            row["emitted"] = value
            self.assertEqual(self.call()["status"], "unknown")
        row["emitted"] = []
        self.assertEqual(self.call()["status"], "satisfied")
        for data in (b'{"revision":1,"revision":1}', b'{"revision":1.0}', b'{"revision":9007199254740992}',
                     b'{}', b'[]', b'null', b'\xff', dict(self.data, revision=True),
                     dict(self.data, initial=[False, 0]), dict(self.data, unexpected=1)):
            self.assertEqual(self.call(data)["status"], "unknown")
        row["action"]["units"] = True
        self.assertEqual(self.call()["status"], "unknown")

    def test_four_pairs_are_independent(self):
        with patch.object(graph, "check", wraps=check) as visited:
            result = self.call(controls=True)
            self.assertEqual(visited.call_count, 9)
            self.assertEqual(len({id(c.args[0]["transitions"]) for c in visited.call_args_list}), 9)
        self.assertEqual(result["score"], {"matched": 4, "total": 4})
        seen = set()
        for case, status in (("control", "satisfied"), ("missing", "unknown"),
                             ("changed_meaning", "violated"), ("new_revision", "stale")):
            pair = result["pairs"][case]
            self.assertTrue(pair["matched"])
            self.assertEqual(len(pair["runs"]), 2)
            for run in pair["runs"]:
                self.assertEqual(run["result"]["status"], status)
                self.assertEqual(run["session"], result["run"])
                self.assertNotIn(run["run"], seen)
                seen.add(run["run"])
        self.assertTrue(self.call(controls=True, previous=result)["audited"])
        self.data["transitions"].pop()
        self.assertEqual(self.call(controls=True)["score"], {"matched": 0, "total": 4})

    def test_same_wrong_outcome_twice_does_not_count(self):
        def wrong(table):
            result = check(table)
            if result["status"] == "violated":
                result["actual"] = ["B"]
            return result
        with patch.object(graph, "check", wrong):
            report = self.call(controls=True)
        self.assertEqual(report["status"], "unknown")
        self.assertEqual(report["score"], dict(matched=3, total=4))

        replay = self.call(controls=True, previous=report)
        self.assertEqual((replay["status"], replay["score"]), ("unknown", report["score"]))

    def test_first_pass_scores_method_subject_and_scope(self):
        trial = graph._trial
        for field in ("method", "subject", "scope"):
            def wrong(*args):
                run = trial(*args)
                if run["case"] == "control" and run["number"] == 2:
                    run[field] = "application"
                return run
            with self.subTest(field=field), patch.object(graph, "_trial", wrong):
                result = self.call(controls=True)
                self.assertEqual(result["status"], "unknown")
                self.assertEqual(result["score"], dict(matched=3, total=4))
                self.assertFalse(result["pairs"]["control"]["matched"])

    def test_recomputed_scores_preserve_the_other_pairs(self):
        report = self.call(controls=True)
        for edit in (lambda r: r.pop(), lambda r: r.append(r[0]), lambda r: r.reverse(),
                     lambda r: r[1].update(run=r[0]["run"]), lambda r: r[1].update(subject="python"),
                     lambda r: r[1].update(scope="application"), lambda r: r[1].update(method="code-ir"),
                     lambda r: r[1]["result"].update(trace=["B1"]), lambda r: r[0].update(number=True),
                     lambda r: r[0]["result"].update(status="satisfied")):
            prior = deepcopy(report)
            edit(prior["pairs"]["missing"]["runs"])
            audit = self.call(controls=True, previous=prior)
            self.assertEqual(audit["status"], "unknown")
            self.assertEqual(audit["score"], dict(matched=3, total=4))
            self.assertFalse(audit["pairs"]["missing"]["matched"])
        altered = deepcopy(report)
        altered["pairs"]["control"]["runs"][0]["revision"] = "other"
        self.assertEqual(self.call(controls=True, previous=altered)["status"], "stale")
        altered = deepcopy(report)
        altered["score"]["matched"] = 9
        self.assertEqual(self.call(controls=True, previous=altered)["score"]["matched"], 0)

    def test_whole_input_and_checker_are_bound(self):
        original = self.call(controls=True)
        self.data["transitions"][0]["emitted"] = []
        result = self.call(controls=True, previous=original)
        self.assertEqual(result["status"], "stale")
        self.assertEqual(result["changed"], ["artifact"])
        self.assertEqual(result["score"], dict(matched=0, total=4))
        self.data = json.loads(TABLE.read_bytes())
        other = self.root / "story.md"
        other.write_bytes(graph.STORY_FILE.read_bytes() + b"\n")
        with patch.object(graph, "STORY_FILE", other):
            result = self.call(controls=True, previous=original)
            self.assertEqual(result["changed"], ["requirements"])
        with patch.object(graph, "check", side_effect=self._drift):
            self.assertEqual(self.call()["status"], "stale")

    def _drift(self, table):
        self.path.write_bytes(b"{}")
        return check(table)


class Expansion(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.work = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.work.cleanup)
        cls.root = Path(cls.work.name)
        cls.text = (SAMPLES / "reserve.py").read_text()
        cls.original = cls.expand(cls.text)

    @classmethod
    def expand(cls, text):
        source = cls.root / "candidate.py"
        source.write_text(text)
        return cli.dispatch(cli.arguments(["expand", str(source), "--requirements",
                                           str(SAMPLES / "requirements.json")]))

    def verify_table(self, data, previous=None):
        path = self.root / "model.json"
        path.write_text(json.dumps(data))
        argv = ["graph", str(path)]
        if previous:
            prior = self.root / "saved.json"
            prior.write_text(json.dumps(previous))
            argv += ["--check", str(prior)]
        return dict(cli.dispatch(cli.arguments(argv)), command="graph", local=True)

    def test_profile_and_binding(self):
        self.assertEqual(self.verify_table(self.original)["status"], "satisfied")
        for edit in (lambda d: d["profile"].pop("initial"),
                     lambda d: d["profile"]["initial"].update(stock=4),
                     lambda d: d["profile"].update(events=["A"]),
                     lambda d: d["table"][0].pop("delta"),
                     lambda d: d["table"][0].update(clause_revision="different"),
                     lambda d: d["table"][0]["before"].update(stock=2),
                     lambda d: d["table"][0].update(source_sha256="different"),
                     lambda d: d["rules"][0].update(predicate="true"),
                     lambda d: d["profile"]["actions"].pop()):
            candidate = deepcopy(self.original)
            edit(candidate)
            self.assertEqual(self.verify_table(candidate)["status"], "unknown")

    def test_open_expansion_preserves_reachable_failure(self):
        data = deepcopy(self.original)
        bad = next(r for r in data["table"] if r["witness"] == ["B4"])
        bad["status"] = "unknown"
        data.update(status="unknown", issues=[bad])
        next(r for r in data["table"] if r["witness"] == ["A1", "A1"])["delta"] = ["A"]
        result = self.verify_table(data)
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["counterexamples"][0]["trace"], ["A1", "A1"])

    def test_requirement_id_is_distinct_from_clause(self):
        path = self.root / "different.json"
        path.write_text((SAMPLES / "requirements.json").read_text().replace('"id": "REQ-1"', '"id": "STOCK-1"'))
        source = self.root / "candidate.py"
        source.write_text(self.text)
        model = cli.dispatch(cli.arguments(["expand", str(source), "--requirements", str(path)]))
        self.assertEqual(model["status"], "valid")
        self.assertIn("STOCK-1", model["inputs"]["requirements"])
        self.assertEqual(self.verify_table(model)["status"], "satisfied")
        model["table"][0]["requirement"]["id"] = "unknown"
        self.assertEqual(self.verify_table(model)["status"], "unknown")

    def test_dependency_graph_checked_after_rehash(self):
        for names in (["other"], ["initial"], ["absent"], ["other", "other"]):
            with self.subTest(dependencies=names):
                data = deepcopy(self.original)
                rule = next(r for r in data["rules"] if r["kind"] == "requires")
                rule["dependencies"] = ["reserve/v1/" + n for n in names]
                binding = {k: rule[k] for k in ("id", "kind", "function", "predicate", "dependencies")}
                rule["revision"] = data["inputs"]["rules"][rule["id"]] = graph.fingerprint(binding)
                data["fingerprint"] = graph.fingerprint(data["inputs"])
                expected = "satisfied" if names == ["other"] else "unknown"
                self.assertEqual(self.verify_table(data)["status"], expected)

    def test_body_can_change_under_identical_rules(self):
        prior = self.verify_table(self.original)
        body = self.text.replace("state[\"stock\"] -= units", "raise RuntimeError('not executed')")
        altered = self.expand(body)
        result = self.verify_table(altered)
        self.assertEqual(result["table"], prior["table"])
        self.assertEqual(result["status"], "satisfied")
        self.assertFalse(result["executed"] or result["code_checked"])
        stale = self.verify_table(altered, prior)
        self.assertEqual(stale["status"], "stale")
        self.assertIn("implementation", stale["changed"])
        self.assertNotIn("rules", stale["changed"])

    def test_open_checkpoint_keeps_the_reachable_counterexample(self):
        text = self.text.replace("    if key in state", "    # @assert seen: true\n    if key in state", 1)
        altered = self.expand(text.replace("old.Units && effects.Count == 0",
                                           "old.Units && effects.Count == 1 && effects.SameKey", 1))
        report = self.verify_table(altered)
        self.assertEqual(report["status"], "unknown")
        self.assertEqual(report["counterexamples"][0]["trace"], ["A1", "A1"])
        next(r for r in altered["rules"] if r["kind"] == "assert")["point"] = []
        self.assertIn("inconsistent rule revision", self.verify_table(altered)["reason"])

    def test_mutated_annotation_reaches_the_checker(self):
        prior = self.verify_table(self.original)
        altered = self.expand(self.text.replace("old.Units && effects.Count == 0",
                                                "old.Units && effects.Count == 1 && effects.SameKey", 1))
        result = self.verify_table(altered)
        self.assertEqual(result["status"], "violated")
        self.assertEqual(result["trace"], ["A1", "A1"])
        self.assertEqual(result["obligation"], "INV-1")
        stale = self.verify_table(altered, prior)
        self.assertIn("rules", stale["changed"])
        self.assertNotIn("implementation", stale["changed"])

    def test_underspecified_effect_remains_open(self):
        weak = self.expand(self.text.replace("old.Units && effects.Count == 0",
                                             "old.Units && effects.Count >= 0", 1))
        self.assertEqual(weak["status"], "unknown")
        self.assertEqual(self.verify_table(weak)["status"], "unknown")
        stale = self.verify_table(weak, self.verify_table(self.original))
        self.assertEqual(stale["status"], "stale")
        self.assertIn("rules", stale["changed"])
        self.assertNotIn("implementation", stale["changed"])
