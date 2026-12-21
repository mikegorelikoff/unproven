import json
import os
from argparse import Namespace
from copy import deepcopy
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from contracts import study

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
PLAN = json.loads((EXAMPLES / "study/plan.json").read_bytes())


class Study(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_require_complete_protocol_before_launch(self):
        args = Namespace(plan=self.root / "plan.json", store=self.root / "run", examples=EXAMPLES)
        with patch.object(study, "accept") as gate, patch.object(study, "session") as session:
            for field in [None, "limits", "costs"]:
                for key in (PLAN[field] if field else PLAN):
                    plan = deepcopy(PLAN)
                    del (plan[field] if field else plan)[key]
                    args.plan.write_text(json.dumps(plan))
                    with self.subTest(key=key), self.assertRaisesRegex(ValueError, key):
                        study.study(args)
            gate.assert_not_called()
            session.assert_not_called()
            self.assertFalse(args.store.exists())

    def test_no_unknown_mode_weak_checks_or_unfunded_plan(self):
        for changes in (dict(pairs=True), dict(pairs=0), dict(pairs=21), dict(model="live"),
                        dict(threshold_pp=-5), dict(interval="independent"), dict(hidden=["retry"]),
                        dict(method="code-ir"), dict(extra=True), dict(costs=dict(PLAN["costs"], review=False)),
                        *(dict(limits=dict(PLAN["limits"], **{key: value})) for key, value in
                          (("series_units",399), ("session_units",9), ("seconds",0), ("paid_calls",1),
                           ("turns",0), ("tool_calls",1)))):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                study.validate(dict(PLAN, **changes))

    def test_fresh_process_and_only_one_contract(self):
        calls = []
        run = subprocess.run

        def inspect(command, **kw):
            self.assertEqual(list(Path(kw["cwd"]).iterdir()), [])
            self.assertEqual(kw["env"], {})
            payload = json.loads(kw["input"])
            self.assertEqual(set(payload), {"task", "source", "response"})
            self.assertNotIn("A4,A1", payload["task"])
            calls.append((kw["cwd"], payload))
            return run(command, **kw)

        with patch.object(subprocess, "run", side_effect=inspect):
            blind, pairs = study.assign(PLAN, EXAMPLES)
        self.assertEqual(len(set(c[0] for c in calls)), 40)
        self.assertTrue(all(not Path(c[0]).exists() for c in calls))
        for i, pair in enumerate(pairs):
            order = [row["arm"] for row in pair["order"]]
            self.assertCountEqual(order, study.ARMS)
            for j, arm in enumerate(order):
                self.assertEqual("@contract" in calls[i*2+j][1]["source"], arm=="contracts")
        self.assertEqual(len(blind), 40)

    def test_actual_timeout_has_no_solution(self):
        with patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("worker", 1)):
            result = study.session(PLAN, "task", "source", "conflict")
        self.assertEqual(result, ("timeout", None))

    def test_failures_keep_spend(self):
        blind, pairs = study.assign(dict(PLAN, series="interruptions", pairs=3), EXAMPLES)
        rows = [s for p in pairs for s in p["order"] if s["arm"] == "contracts"]
        self.assertEqual([r["outcome"] for r in rows], ["error","skipped","timeout"])
        self.assertEqual([r["costs"]["execution"] for r in rows], [2,0,3])
        self.assertEqual(sum(r["solution"] is None for r in blind), 3)

    def test_bad_worker_records_are_failures(self):
        for result in (b'{"outcome":"submitted","solution":null}', b'{"outcome":"typo","solution":null}',
                       b'{"outcome":"submitted","solution":{"arm":"contracts"}}'):
            with patch.object(subprocess, "run", return_value=Namespace(stdout=result)):
                self.assertEqual(study.session(PLAN, "task", "source", "conflict"), ("error", None))
        self.assertEqual(study.session(PLAN, "task", 'return "TODO"', "typo"), ("error", None))

    def test_unverified_source_never_reaches_session(self):
        with patch.object(study, "_read", return_value=b'wrong'), patch.object(study, "session") as session:
            with self.assertRaises(ValueError):
                study.assign(PLAN, EXAMPLES)
            session.assert_not_called()

    def test_stale_keeps_all_assignments_and_costs(self):
        args = Namespace(plan=self.root / "plan.json", store=self.root / "run", examples=EXAMPLES)
        args.plan.write_text(json.dumps(PLAN))

        def change_plan(*args_):
            args.plan.write_text(json.dumps(dict(PLAN, threshold_pp=20)))
            return "error", None

        with patch.object(study, "baseline", return_value={"blind":{"outcome":"passed"}}), \
                patch.object(study, "session", side_effect=change_plan):
            report = study.study(args)
        self.assertEqual(report["status"], "stale")
        self.assertEqual(report["groups"]["baseline"], dict(assigned=20, unsuccessful=20, spent=160))
        key = json.loads((args.store / report["private_key"]).read_bytes())
        self.assertTrue(key["stale"])
        self.assertEqual(len(key["pairs"]), 20)

    def test_e02_path_change_invalidates_study(self):
        before = study.revision(EXAMPLES, PLAN)
        with patch.dict(os.environ, PATH=os.environ["PATH"] + ":/unused"):
            self.assertNotEqual(before["e02"], study.revision(EXAMPLES, PLAN)["e02"])

    def test_requirement_revisions(self):
        names = {p.removeprefix("story-").removesuffix(".md") for p in study.revision(EXAMPLES, PLAN)["requirements"]}
        self.assertEqual(names, {"pair", "decision", "acceptance", "change", "outbox", "race", "cancel"})

    def test_sqlite_version_bound(self):
        before = study.revision(EXAMPLES, PLAN)
        with patch("sqlite3.sqlite_version", "other"):
            self.assertNotEqual(before, study.revision(EXAMPLES, PLAN))
