"""Decision logic only. These synthetic cases do not qualify any installed runtime."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from qualify_docker import FILES, GROUPS, complete, story_checks


class DockerAcceptance(unittest.TestCase):
    def setUp(self):
        extra = set(FILES) - set(GROUPS["base"])
        self.report = {
            "group": "all", "status": "valid", "score": {"matched": 50, "total": 50},
            "languages": {lang: {"status": "valid", "matched": 5, "total": 5} for lang in FILES},
            "runs": [{"run": name, "boundaries": {lang: {"status": "satisfied"} for lang in extra}}
                     for name in ("first", "second")],
        }
        for lang in extra:
            self.report["languages"][lang]["reproduced"] = {"matched": 2, "total": 2}

    def test_complete_shape_and_missing_language(self):
        self.assertTrue(complete(self.report))
        del self.report["languages"]["php"]
        self.assertFalse(complete(self.report))

    def test_two_distinct_runs_required(self):
        self.report["runs"][1]["run"] = "first"
        self.assertFalse(complete(self.report))
        self.report["runs"].pop()
        self.assertFalse(complete(self.report))

    def test_score_alone_cannot_cover_missing_evidence(self):
        for lang in ("php", "java", "c_sharp"):
            with self.subTest(lang=lang):
                boundary = self.report["runs"][1]["boundaries"][lang]
                boundary["status"] = "unknown"
                self.assertFalse(complete(self.report))
                boundary["status"] = "satisfied"
                replay = self.report["languages"][lang]["reproduced"]
                replay["matched"] = 1
                self.assertFalse(complete(self.report))
                replay["matched"] = 2

    def test_stale_or_partial_never_passes(self):
        for status in ("unknown", "stale", "invalid"):
            self.report["status"] = status
            self.assertFalse(complete(self.report))
        self.report["status"] = "valid"
        self.report["score"]["matched"] = 35
        self.assertFalse(complete(self.report))

    def control_fixture(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        folder = Path(temp.name)
        for item in self.report["runs"]:
            item["records"] = [dict(language=k, case="effect", steps=[dict(observation={"id": k})])
                               for k in FILES]
            item["replays"] = {lang: {variant: {"credited": True}
                                      for variant in ("duplicate-event", "ignore-conflict")}
                               for lang in FILES if lang not in GROUPS["base"]}
        (folder / "qualification.json").write_text(json.dumps(self.report))
        return folder

    def simulated_check(self, group, folder, output, flag, path):
        self.assertEqual((group, flag), ("all", "--check"))
        raw = json.loads(path.read_bytes())
        self.assertEqual(raw["runs"][0], self.report["runs"][0])
        lang, = [r["language"] for r in raw["runs"][1]["records"]
                 if r["steps"][-1]["observation"] is None]
        self.assertEqual(raw["score"], self.report["score"])
        checked = deepcopy(self.report)
        checked["runs"][1]["replays"][lang]["duplicate-event"]["credited"] = False
        checked["languages"][lang].update(status="unknown", matched=4,
                                          reproduced={"matched": 1, "total": 2})
        checked["score"]["matched"] -= 1
        checked.update(checked_saved=True, status="unknown",
                       pairs=[dict(language=lang, case="effect", errors=["missing observation"])])
        return checked

    def test_six_independent_controls_leave_the_archive_intact(self):
        folder = self.control_fixture()
        with patch("qualify_docker.run", side_effect=self.simulated_check) as check:
            stories = story_checks(folder, self.report)
        self.assertEqual(check.call_count, 6)
        for story, group in (("3.2", "dynamic"), ("3.3", "managed")):
            outcome = stories[story]
            self.assertEqual(outcome["status"], "satisfied")
            self.assertEqual(outcome["score"], {"matched": 15, "total": 15})
            self.assertEqual(set(outcome["controls"]), set(GROUPS[group]))
            for lang, control in outcome["controls"].items():
                self.assertEqual(control["pair"]["language"], lang)
                self.assertEqual(control["group_score"], {"matched": 14, "total": 15})
                self.assertEqual(control["score"], {"matched": 49, "total": 50})
                self.assertEqual(control["replay_credits"][1],
                                 {"duplicate-event": False, "ignore-conflict": True})
        self.assertEqual(json.loads((folder / "qualification.json").read_bytes()), self.report)

    def test_unavailable_runtime_leaves_its_story_open(self):
        self.report["languages"]["php"].update(status="unknown", matched=0, reason="unavailable")
        self.report.update(status="unknown", score={"matched": 45, "total": 50})
        folder = self.control_fixture()
        with patch("qualify_docker.run", side_effect=self.simulated_check) as check:
            stories = story_checks(folder, self.report)
        self.assertEqual(check.call_count, 5)
        self.assertEqual(stories["3.2"]["status"], "unknown")
        self.assertEqual(stories["3.2"]["score"], {"matched": 10, "total": 15})
        self.assertEqual(stories["3.2"]["controls"]["php"]["status"], "unavailable")
        self.assertEqual(stories["3.3"]["status"], "satisfied")

    def test_correct_totals_do_not_hide_a_retained_replay(self):
        def incorrect(*args):
            checked = self.simulated_check(*args)
            checked["languages"][checked["pairs"][0]["language"]]["reproduced"]["matched"] = 2
            return checked
        with patch("qualify_docker.run", side_effect=incorrect):
            with self.assertRaisesRegex(ValueError, "pair and replay"):
                story_checks(self.control_fixture(), self.report)

    def test_correct_totals_do_not_hide_the_wrong_revocation(self):
        def incorrect(*args):
            checked = self.simulated_check(*args)
            lang = checked["pairs"][0]["language"]
            replays = checked["runs"][1]["replays"][lang]
            replays["duplicate-event"]["credited"] = True
            replays["ignore-conflict"]["credited"] = False
            return checked
        with patch("qualify_docker.run", side_effect=incorrect):
            with self.assertRaisesRegex(ValueError, "pair and replay"):
                story_checks(self.control_fixture(), self.report)
