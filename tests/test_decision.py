from copy import deepcopy
from itertools import product
import json
from pathlib import Path
import unittest
from argparse import Namespace
from unittest.mock import patch
from uuid import uuid4

from contracts import decision
from contracts.study import ARMS, COSTS, FIXED

PLAN = json.loads((Path(__file__).resolve().parents[1] / "examples/study/plan.json").read_bytes())


def rows(deltas):
    return [{arm: dict(passed=(d == (1 if arm=="contracts" else -1)), costs=COSTS, elapsed_ns=1,
                       false_closure=False, regressions=[]) for arm in ARMS} for d in deltas]


class Decision(unittest.TestCase):
    def test_exact_paired_percentiles(self):
        for values in ([1,-1,0,0], [1,-1,1,1,0], [-1], [1,1], [0,0,0]):
            n = len(values)
            all_means = sorted(100*sum(x)/n for x in product(values, repeat=n))
            expected = [all_means[(n**n*p-1)//40] for p in (1,39)]
            self.assertEqual(decision.interval(values), expected)
        self.assertNotEqual(decision.interval([0]*18+[1]*2), decision.interval([1]*11+[-1]*9))

    def test_decision_boundaries(self):
        gain = rows([1]*20)
        for data, reason, changes in [
                ([], "empty", {}), (rows([-1]*20), "interval", {}),
                (rows([1]*2+[0]*18), "interval", {}),
                (rows([1]*19+[0]), "threshold", {"threshold_pp":96}),
                (gain, "series budget", {"limits":dict(PLAN["limits"], series_units=399)}),
                (gain, "session budget", {"limits":dict(PLAN["limits"], session_units=9)}),
                (gain[:-1], "incomplete", {})]:
            with self.subTest(reason=reason):
                result = decision.summarize(data, dict(PLAN, **changes))
                self.assertEqual(result["decision"], "stop")
                self.assertIn(reason, result["reasons"])
                if not data:
                    self.assertIsNone(result["difference_pp"])
                    self.assertIsNone(result["interval_pp"])
        self.assertEqual(decision.summarize(gain, dict(PLAN, threshold_pp=100))["decision"], "training_only_met")

    def test_all_costs_and_zero_success(self):
        data = rows([1]*10+[0]*10)
        for pair in data:
            pair["contracts"]["costs"] = dict(preparation=2, execution=5, review=2, maintenance=1)
        data[0]["contracts"]["costs"] = dict(preparation=2, execution=0, review=7, maintenance=1)
        data[1]["contracts"]["costs"] = dict(preparation=2, execution=0, review=7, maintenance=1)
        groups = decision.summarize(data, PLAN)["groups"]
        self.assertEqual(groups["contracts"]["costs"], dict(preparation=40, execution=90, review=50, maintenance=20))
        self.assertEqual(groups["contracts"]["cost_per_success"], 20)
        self.assertIsNone(groups["baseline"]["cost_per_success"])

    def test_hidden_regression_and_incomplete_evidence(self):
        good = {name:dict(status="satisfied", method="bounded-samples") for name in FIXED["hidden"]}
        for state in ("unknown","stale","violated",None):
            checks = deepcopy(good)
            if state is None:
                del checks["retry"]
            else:
                checks["retry"]["status"] = state
            self.assertFalse(decision.passed(checks, PLAN))
        self.assertFalse(decision.passed(good, dict(PLAN, method="code-ir")))
        self.assertTrue(decision.passed(good, PLAN))

    def test_join_by_token_only(self):
        pairs, grades = [], {}
        for i in range(20):
            order = []
            for arm in ARMS:
                token = uuid4().hex
                order.insert(0,dict(id=token, arm=arm, costs=COSTS, outcome="submitted", elapsed_ns=1,
                                    prompt="a"*64 if arm=="contracts" else "b"*64))
                grades[token] = dict(submitted=True, passed=i<(14 if arm=="contracts" else 12),
                                     regressions=[], false_closure=False)
            pairs.append(dict(pair=uuid4().hex, order=order))
        first = decision.join(pairs, grades, PLAN)
        self.assertEqual(first, decision.join(pairs, dict(reversed(grades.items())), PLAN))
        self.assertEqual(decision.summarize(first, PLAN)["difference_pp"], 10)
        pairs[0]["order"][0]["id"] = pairs[1]["order"][0]["id"]
        with self.assertRaises(ValueError):
            decision.join(pairs, grades, PLAN)

    def test_no_treatment_in_blind_record(self):
        token = uuid4().hex
        for bad in ([dict(id=token, arm="baseline", solution=None)],
                    [dict(id=token, solution=None)]*2,
                    [dict(id=token, solution={"claimed_ready": True, "arm":"contracts"})]):
            with self.assertRaises(ValueError):
                padding = [dict(id=uuid4().hex, solution=None) for _ in range(40-len(bad))]
                decision.grade(dict(submissions=bad+padding), PLAN, {})

    def test_missing_defect_does_not_use_passing_control(self):
        runs = {name: {"control": dict(method="bounded-samples", status="satisfied", revision="a")}
                for name in FIXED["hidden"]}
        runs["rule-change"]["conflict"] = runs["retry"]["control"]
        solution = dict(claimed_ready=True, reply="conflict", service="duplicate-event")
        rows = [dict(id=uuid4().hex, solution=solution) for _ in range(40)]
        with self.assertRaisesRegex(ValueError, "missing observation"):
            decision.grade(dict(submissions=rows), PLAN, runs)

    def test_blind_assessment_precedes_key_access(self):
        calls = []

        def read(path):
            calls.append(path.name)
            if path.name == "plan.json":
                return json.dumps(PLAN).encode()
            return b"{}"

        args = Namespace(plan=Path("plan.json"), store=Path("study"), examples=Path("examples"), digest="")
        with patch.object(decision, "_read", side_effect=read), patch.object(decision, "revision"), \
                patch.object(decision, "hidden_runs"), \
                patch.object(decision, "grade", side_effect=lambda *a: calls.append("graded") or {}):
            result = decision.score(args)
        self.assertEqual(result["decision"], "stop")
        self.assertEqual(calls, ["plan.json","blind.json","graded","key.json"])
