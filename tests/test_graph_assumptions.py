"""Exercise protected graph premises, independent field checks and real edge budgets."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from contracts import cli, graph, graph_rules
from contracts.graph_assumptions import PROTECTED

ROOT = Path(__file__).resolve().parents[1]
TABLE = ROOT / "examples/reserve/graph.json"
EVENTS = {"event-keys", "event-count", "whole-journal", "reserve"}


class Assumptions(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.data = json.loads(TABLE.read_bytes())
        self.plan = deepcopy(PROTECTED)

    def call(self, *, limit=None, saved=None, controls=False, raw=None):
        table = self.root / "table.json"
        spec = self.root / "assumptions.json"
        table.write_text(json.dumps(self.data))
        spec.write_bytes(json.dumps(self.plan).encode() if raw is None else raw)
        argv = ["graph", str(table), "--assumptions", str(spec)]
        if limit is not None:
            argv += ["--max-edges", str(limit)]
        if controls:
            argv.append("--controls")
        if saved is not None:
            archive = self.root / "archive.json"
            archive.write_text(json.dumps(saved))
            argv += ["--check", str(archive)]
        result = cli.dispatch(cli.arguments(argv))
        self.assertFalse(result["executed"] or result["code_checked"] or result["ci_eligible"])
        return dict(result, command="graph", local=True)

    def test_every_goal_and_dependency_is_checked_against_protected_map(self):
        original = self.call()
        self.assertEqual(original["status"], "satisfied")
        self.assertTrue(all(g["status"] == "satisfied" for g in original["goals"].values()))
        self.assertTrue(self.call(saved=original)["audited"])
        for name, parents in PROTECTED["goals"].items():
            for parent in [None, *parents]:
                with self.subTest(goal=name, parent=parent):
                    self.plan = deepcopy(PROTECTED)
                    if parent is None:
                        del self.plan["goals"][name]
                    else:
                        self.plan["goals"][name].remove(parent)
                    result = self.call(controls=True)
                    self.assertEqual(result["status"], "unknown")
                    self.assertEqual(result["score"]["matched"], 0)
                    self.assertNotIn("pairs", result)
                    self.assertEqual(result["replay_scope"], "reserve/v1")
                    self.assertIn(name, result["issues"])
                    affected = {name, "reserve"}
                    if name in {"event-count", "event-keys"}:
                        affected.add("whole-journal")
                    for goal, row in result["goals"].items():
                        self.assertEqual(row["status"], "unknown" if goal in affected else "satisfied")
                    audit = self.call(saved=original)
                    self.assertEqual(audit["status"], "stale")
                    self.assertEqual(audit["replay_scope"], "reserve/v1")
                    self.assertEqual(set(audit["stale_goals"]), set(original["goals"]))

    def test_each_of_two_common_ancestors_blocks_both_paths(self):
        for name, value in (("journal", "partition A"), ("observer", "stub")):
            self.plan = deepcopy(PROTECTED)
            self.plan["premises"][name] = value
            result = self.call()
            self.assertEqual(result["status"], "unknown")
            goals = result["goals"]
            self.assertEqual({k for k, v in goals.items() if v["status"] == "unknown"}, EVENTS)
            self.assertEqual(goals["reply"]["status"], "satisfied")
            self.assertEqual(goals["stock"]["status"], "satisfied")
            self.assertEqual(goals["reserve"]["blocked_by"], [
                [name, "event-count", "whole-journal", "reserve"],
                [name, "event-keys", "whole-journal", "reserve"]])
            if name == "observer":
                self.assertIn("stub", result["issues"][name])
            self.assertTrue(self.call(saved=result)["audited"])

    def test_changes_under_same_id_and_reverse_change_are_scoped(self):
        prior = self.call()
        self.plan["premises"]["journal"] = "partition A"
        narrowed = self.call()
        for old, expected in ((prior, "unknown"), (narrowed, "satisfied")):
            result = self.call(saved=old)
            self.assertEqual(result["status"], "stale")
            self.assertEqual(result["changed"], ["assumptions"])
            self.assertEqual(result["changed_premises"], ["journal"])
            self.assertEqual(set(result["stale_goals"]), EVENTS)
            self.assertEqual(self.call()["status"], expected)
            self.plan = deepcopy(PROTECTED)
        self.plan["premises"]["state"] = "partial state"
        self.assertEqual(set(self.call(saved=prior)["stale_goals"]), set(prior["goals"]))

    def test_untrusted_maps_never_supply_their_own_proof(self):
        for change in (lambda p: p.update(status="satisfied"), lambda p: p.pop("goals"),
                       lambda p: p.update(goals=[]), lambda p: p["goals"].update(extra=["reserve"]),
                       lambda p: p["goals"]["whole-journal"].append("reserve"),
                       lambda p: p["goals"]["event-count"].append("observer"),
                       lambda p: p["goals"].update(reply=[None]),
                       lambda p: p["premises"].pop("journal"),
                       lambda p: p["premises"].update(observer=True)):
            self.plan = deepcopy(PROTECTED)
            change(self.plan)
            result = self.call()
            self.assertEqual(result["status"], "unknown")
            self.assertEqual(result["goals"]["reserve"]["status"], "unknown")
        for raw in (b'{"goals":{},"goals":{}}', b'[]', b'not-json'):
            self.assertEqual(self.call(raw=raw)["status"], "unknown")

    def test_budget_counts_real_comparisons_and_lists_reference_suffix(self):
        self.data["transitions"].reverse()
        rows = list(reversed(self.data["transitions"]))
        for limit in [*range(49), 100]:
            with self.subTest(limit=limit), patch.object(graph_rules, "transition",
                                                         wraps=graph_rules.transition) as visited:
                report = self.call(limit=limit)
                budget = report["budget"]
                self.assertEqual(visited.call_count, min(limit, 48))
                self.assertEqual((budget["checked"], budget["total"], budget["limit"]),
                                 (min(limit, 48), 48, limit))
                self.assertEqual([(r["before"], r["action"]) for r in budget["unchecked"]],
                                 [(r["before"], r["action"]) for r in rows[limit:]])
                status = "unknown" if limit < 48 else "satisfied"
                self.assertEqual(report["status"], status)
                self.assertTrue(all(g["status"] == status for g in report["goals"].values()))

    def test_no_counterexample_past_limit_and_no_lost_early_failure(self):
        self.data["transitions"][-1]["reply"] = "reserved"
        result = self.call(limit=47, controls=True)
        self.assertEqual(result["counterexamples"], [])
        self.assertNotIn("pairs", result)
        self.assertEqual(result["score"], {"matched": 0, "total": 4})
        self.assertEqual(result["budget"]["unchecked"][0]["trace"], ["A2", "B1", "B4"])
        self.assertEqual(self.call(limit=48)["status"], "violated")
        self.data["transitions"][0]["available"] = 1
        report = self.call(limit=47)
        self.assertEqual(report["status"], "unknown")
        self.assertEqual([x["trace"] for x in report["counterexamples"]], [["A1"]])
        self.assertEqual(report["goals"]["stock"]["matched"], 46)

    def test_goal_observations_are_not_copied_from_overall_result(self):
        row = self.data["transitions"][0]
        row.update(available=0, reply="conflict", emitted=["B"])
        goals = self.call()["goals"]
        self.assertEqual(goals["reply"]["status"], "violated")
        self.assertEqual(goals["stock"]["status"], "violated")
        self.assertEqual(goals["event-count"]["status"], "satisfied")
        self.assertEqual(goals["event-keys"]["status"], "violated")
        self.assertEqual(goals["whole-journal"]["status"], "violated")
        self.plan["premises"]["observer"] = "stub"
        report = self.call()
        self.assertEqual(report["status"], "unknown")
        self.assertEqual(report["goals"]["reply"]["status"], "violated")
        self.assertEqual(report["goals"]["whole-journal"]["status"], "unknown")
        self.assertEqual(report["counterexamples"][0]["field"], "reply")

    def test_audit_cannot_promote_an_unfinished_goal(self):
        partial = self.call(limit=47)
        self.assertTrue(self.call(limit=47, saved=partial)["audited"])
        self.assertEqual(self.call(limit=48, saved=partial)["status"], "stale")
        for change in (lambda r: r["goals"]["reply"].update(status="satisfied"),
                       lambda r: r["budget"].update(unchecked=[]), lambda r: r.update(status="satisfied"),
                       lambda r: r["protected"]["goals"].pop("reserve")):
            edited = deepcopy(partial)
            change(edited)
            result = self.call(limit=47, saved=edited)
            self.assertEqual(result["status"], "unknown")
            self.assertNotIn("audited", result)

    def test_manifest_reread_and_limit_validation(self):
        def drift(table):
            (self.root / "assumptions.json").write_text("{}")
            return graph_rules.check(table)
        with patch.object(graph, "check", side_effect=drift):
            self.assertEqual(self.call()["status"], "stale")
        for limit in ("-1", "0.5", "9007199254740992"):
            with self.assertRaises(ValueError):
                self.call(limit=limit)
        with self.assertRaises(ValueError):
            cli.arguments(["graph", "table", "--max-edges", "0", "--max-edges", "48"])

    def test_partial_row_keeps_independent_reply_counterexample(self):
        row = self.data["transitions"][0]
        row["reply"] = "conflict"
        del row["emitted"]
        for limit in (48, 47):
            with self.subTest(limit=limit):
                result = self.call(limit=limit)
                self.assertEqual(result["status"], "unknown")
                self.assertEqual(result["goals"]["reply"]["status"], "violated" if limit == 48 else "unknown")
                self.assertEqual(result["goals"]["whole-journal"]["status"], "unknown")
                self.assertEqual([(v["field"], v["trace"]) for v in result["counterexamples"]], [("reply", ["A1"])])

        row["emitted"] = None
        result = self.call()
        self.assertEqual(result["reason"], "invalid event delta")
        self.assertEqual(result["goals"]["reply"]["status"], "violated")
        self.assertEqual(result["counterexamples"][0]["trace"], ["A1"])

    def test_stub_never_supplies_a_violation_or_masks_a_reply(self):
        self.plan["premises"]["observer"] = "stub"
        self.data["transitions"][0]["emitted"] = []
        self.data["transitions"][3]["reply"] = "conflict"
        for limit in (48, 47):
            with self.subTest(limit=limit):
                result = self.call(limit=limit)
                self.assertEqual(result["status"], "unknown")
                self.assertEqual(result["goals"]["whole-journal"]["status"], "unknown")
                self.assertEqual([(v["field"], v["trace"]) for v in result["counterexamples"]], [("reply", ["B1"])])

    def test_missing_or_duplicate_row_does_not_spend_a_successful_check(self):
        original = self.data["transitions"]
        for rows, reason in ((original[1:], "missing edge"), (original + [original[0]], "duplicate edge")):
            with self.subTest(reason=reason):
                self.data["transitions"] = rows
                result = self.call(limit=47)
                self.assertEqual(result["budget"]["checked"], 46)
                self.assertEqual([e["trace"] for e in result["budget"]["unchecked"]], [["A1"], ["A2", "B1", "B4"]])
                self.assertTrue(any(g["reason"] == reason and g["trace"] == ["A1"] for g in result["gaps"]))

    def test_unavailable_manifest_demands_whole_replay(self):
        prior = self.call()

        def verify(result):
            self.assertEqual(result["status"], "stale")
            self.assertEqual(result["replay_scope"], "reserve/v1")
            self.assertEqual(set(result["stale_goals"]), set(prior["goals"]))

        for raw in (b'{', b'{"a":1,"a":2}'):
            with self.subTest(raw=raw):
                verify(self.call(raw=raw, saved=prior))
        missing = self.root / "absent.json"
        verify(cli.dispatch(cli.arguments(["graph", str(self.root / "table.json"), "--assumptions",
                                           str(missing), "--check", str(self.root / "archive.json")])))

        def drift(table):
            (self.root / "assumptions.json").write_text("{}")
            return graph_rules.check(table)
        with patch.object(graph, "check", side_effect=drift):
            verify(self.call())

    def test_modifying_a_returned_map_does_not_mutate_the_verifier(self):
        # Exercise the in-process API as well as serialized reports.
        before = cli.dispatch(cli.arguments(["graph", str(TABLE)]))
        submitted = before["assumptions"]
        with patch.dict(PROTECTED["premises"]), patch.dict(PROTECTED["goals"]):
            parents = before["goals"]["reply"]["depends_on"]
            self.assertIsNot(parents, PROTECTED["goals"]["reply"])
            parents.clear()
            submitted["premises"]["observer"] = "stub"
            self.plan = submitted
            result = self.call()
            self.assertEqual(result["status"], "unknown")
            self.assertEqual(result["protected"]["premises"]["observer"], "ordered transition deltas")
            self.assertEqual(result["goals"]["reply"]["depends_on"], ["state"])
            self.assertEqual(before["protected"], PROTECTED)
