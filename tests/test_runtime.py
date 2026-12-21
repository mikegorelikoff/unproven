from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from contracts import protocol
from contracts.cli import main
from contracts.evidence import runtime_identity
from contracts.runtime import verify
from contracts.samples import RESERVE
from contracts.source import parse_source


EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
PAY = EXAMPLES / "payment/payment.go"
PY = EXAMPLES / "reserve/reserve.py"
TS = EXAMPLES / "reserve/reserve.ts"


def invoke(exit_code, *args):
    out = StringIO()
    with redirect_stdout(out):
        code = main(list(map(str, args)))
    result = json.loads(out.getvalue())
    if code != exit_code or not result["local"]:
        raise AssertionError((code, result))
    return result


class Payment(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name)
        cache = os.environ.get("GOCACHE") or str(cls.root / "go-cache")
        env = patch.dict(os.environ, GOCACHE=cache, GOPROXY="off")
        env.start()
        cls.addClassCleanup(env.stop)

    def test_correct_retry_and_replay(self):
        before = PAY.read_bytes()
        control = invoke(0, "verify", PAY)
        self.assertEqual([o["delta"] for o in control["observations"]], [[1500], []])
        self.assertEqual([o["facts"]["old.Paid"] for o in control["observations"]], [False, True])
        broken = invoke(1, "verify", PAY, "--variant", "duplicate-charge")
        failure = broken["first_failure"]
        self.assertEqual(failure["id"], "payment.accept/v1/once")
        self.assertEqual(failure["step"], 2)
        self.assertEqual(failure["facts"]["effects.Charges"], 1)
        self.assertEqual(failure["facts"]["result.Cents"], 1500)
        self.assertEqual(broken["observations"][1]["rules"]["receipt"], "satisfied")
        report = self.root / "duplicate.json"
        report.write_text(json.dumps(broken))
        self.assertEqual(invoke(1, "replay", PAY, report)["first_failure"]["id"], failure["id"])
        invoke(0, "replay", PAY, report, "--variant", "control")
        changed = self.root / "changed.go"
        changed.write_text(PAY.read_text().replace("paid.Cents == req.Cents", "true"))
        invoke(1, "diff", PAY, changed)
        invoke(4, "replay", changed, report)
        broken["reproducer"]["steps"][0]["cents"] = 1
        report.write_text(json.dumps(broken))
        invoke(4, "replay", PAY, report)
        self.assertEqual(PAY.read_bytes(), before)

    def test_wrong_local_and_open_dependency(self):
        result = invoke(1, "verify", PAY, "--variant", "wrong-amount")
        first = result["first_failure"]
        self.assertEqual(first["id"], "payment.accept/v1/exact")
        self.assertIn("@assert exact:", PAY.read_text().splitlines()[first["line"] - 1])
        self.assertEqual(first["facts"]["paid.Cents"], 1501)
        self.assertEqual(result["observations"][0]["rules"]["receipt"], "unknown")

    def test_no_visit(self):
        source = self.root / "early.go"
        source.write_text(PAY.read_text().replace("// @assert", "if req.Cents > 0 { return paid }\n\t// @assert"))
        result = invoke(3, "verify", source)
        for name in ("exact", "returned", "receipt"):
            self.assertEqual(result["observations"][0]["rules"][name], "unknown")
        for rule, reason in (("exact", "assertion not visited"), ("receipt", "open dependencies")):
            self.assertIn(reason, result["observations"][0]["reasons"][rule])
            summary = next(r for r in result["rules"] if r["id"].endswith("/" + rule))
            self.assertIn(reason, summary["reason"])

    def test_preloaded_payment_and_state_discontinuity(self):
        source = self.root / "state.go"
        source.write_text(PAY.read_text().replace("make(map[string]Receipt)",
                                                  'map[string]Receipt{"K": {Cents: 1500}}'))
        result = invoke(1, "verify", source)
        self.assertEqual(result["first_failure"]["id"], "payment.accept/v1/initial")
        source.write_text(PAY.read_text().replace("_, before :=", "delete(ledger, req.Key)\n\t\t\t_, before :="))
        result = invoke(3, "verify", source)
        self.assertIn("state discontinuity", result["first_failure"]["reason"])
        self.assertEqual(len(result["reproducer"]["steps"]), 2)

    def test_gateway_prefix_must_be_preserved(self):
        for action in ("gateway[0]++", "gateway = nil"):
            source = self.root / "prefix.go"
            source.write_text(PAY.read_text().replace("if !found ||", f"if found {{ {action} }}\n\tif !found ||"))
            result = invoke(3, "verify", source)
            self.assertIn("missing journal", result["reason"])
            self.assertNotIn("delta", result["observations"][1])
            self.assertEqual(result["observations"][1]["rules"]["once"], "unknown")

    def test_missing_journal(self):
        result = invoke(3, "verify", PAY, "--variant", "missing-journal")
        self.assertEqual(result["observations"][1]["rules"]["once"], "unknown")

    def test_missing_previous_state(self):
        source = self.root / "partial.go"
        source.write_text(PAY.read_text().replace('"old.Paid": before, ', '')
                          .replace('_, before := ledger[req.Key]', ''))
        result = invoke(3, "verify", source)
        self.assertIn("old.Paid", result["first_failure"]["reason"])
        self.assertEqual(result["observations"][1]["rules"]["once"], "unknown")

    def test_static_replay_never_executes_and_checks_revision(self):
        report = self.root / "static.json"
        saved = invoke(0, "check-code", PAY, "--goal", "receipt")
        report.write_text(json.dumps(saved))
        with patch.object(protocol, "execute", side_effect=AssertionError):
            self.assertEqual(invoke(0, "replay", PAY, report)["status"], "conditional")
            for change in [PAY.read_text().replace("return paid", "return Receipt{}"),
                           PAY.read_text().replace("paid.Cents == req.Cents", "true"), "???"]:
                changed = self.root / "changed.go"
                changed.write_text(change)
                self.assertEqual(invoke(4, "replay", changed, report)["status"], "stale")
            saved["goal"]["id"] = "payment.accept/v1/returned"
            report.write_text(json.dumps(saved))
            invoke(4, "replay", PAY, report)

    def test_false_comment_alone_fails(self):
        source = self.root / "lie.go"
        source.write_text(PAY.read_text().replace("paid.Cents == req.Cents", "paid.Cents != req.Cents"))
        result = invoke(1, "verify", source)
        self.assertEqual(result["first_failure"]["id"], "payment.accept/v1/exact")


class Reservation(unittest.TestCase):
    def altered(self, text):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        path = Path(root.name) / "reserve.py"
        path.write_text(text)
        return path

    def test_reject_duplicate_and_nested_entries(self):
        for addition in ("def reserve(): pass", "def wrap():\n    def reserve(): pass"):
            file = self.altered(PY.read_text() + "\n" + addition)
            result = invoke(2, "verify", file)
            self.assertRegex(result["reason"], r"reserve.py:\d+: expected one top-level reserve")
        inner = self.altered("def wrap():\n    # @contract reserve/v1\n    # @requires x: true\n"
                             "    def reserve(): pass")
        invoke(2, "verify", inner)

    def test_state_continuity(self):
        prior = {"new.Stock": 2, "new.Units": 1, "new.Other": 0}
        current = {"old.Stock": 2, "old.Units": 0, "old.Other": 1}
        RESERVE.check_continuity(prior, current, True)
        for field in current:
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "state discontinuity"):
                RESERVE.check_continuity(prior, current | {field: 3}, True)
        file = self.altered(PY.read_text().replace('key = action["key"]',
            'if step == 3: state = dict(stock=3, accepted={}, events=[])\n            key = action["key"]'))
        result = invoke(3, "verify", file)
        self.assertIn("state discontinuity", result["reason"])
        self.assertEqual(len(result["reproducer"]["steps"]), 3)

    def test_projection_failure_prefix_and_replay(self):
        file = self.altered(PY.read_text().replace('else "conflict"', 'else "bad-reply"'))
        result = invoke(3, "verify", file)
        self.assertGreater(result["unknown_traces"], 0)
        report = file.with_suffix(".json")
        report.write_text(json.dumps(result))
        for row in (result, invoke(3, "replay", file, report)):
            self.assertEqual(row["first_failure"]["step"], 2)
            self.assertEqual(row["first_failure"]["observation"]["reply"], "bad-reply")
            self.assertIn("unrecognized reply", row["first_failure"]["reason"])
            self.assertEqual(row["reproducer"]["steps"], [{"key": "A", "units": 1}, {"key": "A", "units": 2}])

    def test_case_diagnostics(self):
        guard = "old.Units != 0 && old.Units != req.Units"
        for change, reason, rule in [
                ("old.Units != 0", "overlapping cases: INV-1, REQ-2", "reserve/v1/INV-1"),
                ("false", "no matching case", "reserve/v1"),
                ("missing.Units == 1", "missing.Units", "reserve/v1/REQ-2")]:
            with self.subTest(change=change):
                result = invoke(3, "verify", self.altered(PY.read_text().replace(guard, change)))
                self.assertIn(reason, result["first_failure"]["reason"])
                self.assertEqual(result["first_failure"]["id"], rule)

    def test_shared_contract(self):
        def signature(path):
            return [(r.kind, r.name, r.text, r.deps) for r in parse_source(path).single().rules.values()]
        self.assertEqual(signature(PY), signature(TS))

    def test_real_corpus(self):
        for path in (PY, TS):
            for variant, expected, code, rule in [
                    ("control", 0, 0, None), ("duplicate-event", 62, 1, "INV-1"),
                    ("ignore-conflict", 116, 1, "REQ-2"), ("missing-journal", 0, 3, None)]:
                with self.subTest(path=path, variant=variant):
                    result = invoke(code, "verify", path, "--variant", variant)
                    self.assertEqual((result["traces"], result["observed_steps"]), (258, 726))
                    self.assertEqual(result["failed_traces"], expected)
                    if code == 3:
                        self.assertEqual(result["unknown_traces"], 258)
                    if not expected:
                        continue
                    first = result["first_failure"]
                    self.assertEqual(first["id"], "reserve/v1/" + rule)
                    self.assertEqual(first["step"], 2)
                    self.assertEqual(first["steps"], [{"key": "A", "units": 1},
                                                      {"key": "A", "units": 1 if expected == 62 else 2}])
                    if variant == "duplicate-event":
                        self.assertEqual(first["observation"]["delta"], ["A"])
                        self.assertEqual(first["observation"]["reply"], "reserved")
                    with tempfile.TemporaryDirectory() as root:
                        report = Path(root) / "report.json"
                        report.write_text(json.dumps(result))
                        repeat = invoke(1, "replay", path, report)
                        self.assertEqual(repeat["first_failure"]["id"], first["id"])
                        self.assertEqual(repeat["observed_steps"], 2)
                        fixed = invoke(0, "replay", path, report, "--variant", "control")
                        self.assertEqual(fixed["previous_run"], result["run"])

    def test_rules_drive_check_and_cases_must_partition(self):
        for mutation, code in [("result.Reply == 2", 1), ("result.Reply == 1", 0)]:
            with tempfile.TemporaryDirectory() as root:
                file = Path(root) / "reserve.py"
                file.write_text(PY.read_text().replace("result.Reply == 1", mutation, 1))
                invoke(code, "verify", file)
        for condition in ("true", "false"):
            with tempfile.TemporaryDirectory() as root:
                file = Path(root) / "reserve.py"
                file.write_text(PY.read_text().replace("old.Units == req.Units =>", condition + " =>"))
                invoke(3, "verify", file)


class Protocol(unittest.TestCase):
    def test_bad_method_and_toolchain_change(self):
        with tempfile.TemporaryDirectory() as root:
            report = Path(root) / "report.json"
            report.write_text('{"method":[]}')
            invoke(2, "replay", PY, report)
            saved = invoke(0, "verify", PY)
            report.write_text(json.dumps(saved))
            with patch("contracts.runtime.runtime_identity", return_value="changed"):
                invoke(4, "replay", PY, report)
        with patch("contracts.evidence.shutil.which", side_effect=OSError):
            self.assertEqual(runtime_identity("typescript"), "unavailable")

    def test_stream_limits_and_timeout(self):
        with tempfile.TemporaryDirectory() as root, patch.object(protocol, "OUTPUT_LIMIT", 8192):
            file = Path(root) / "overflow.py"
            for name in ("stdout", "stderr"):
                file.write_text(PY.read_text().replace("    main()", f"    while True: sys.{name}.write('x' * 4096)"))
                result = invoke(3, "verify", file)
                self.assertIn(f"output limit ({name})", result["reason"])
            file.write_text(PY.read_text().replace("    main()", "    import time\n    time.sleep(20)"))
            with patch.object(protocol, "TIMEOUT", 0.1):
                self.assertIn("timeout", invoke(3, "verify", file)["reason"])

    def test_decode_rejects_bad_json(self):
        for data in (b'{"x":true,"x":1}', b'{"a":1.0}', b'{"a":NaN}',
                     b'{"n":9007199254740992}', b'{}{}', b'[]', b'\xff'):
            with self.subTest(data=data), self.assertRaises(ValueError):
                protocol.decode(data)

    def test_bad_packets(self):
        header = dict(type="capabilities", version=1, run="run", observer="go")
        reset = dict(type="reset", run="run", trace=1, ok=True)
        record = dict(type="observe", run="run", trace=1, step=1, call="1:1", complete=True)
        close = dict(type="close", run="run", ok=True)

        def read(*packets):
            data = "".join(json.dumps(p) + "\n" for p in packets).encode()
            return list(protocol.observations(data, "run", "go", [[{}]]))

        self.assertEqual(len(read(header, reset, record, close)), 1)
        for changes in (dict(run="bad"), dict(trace=2), dict(step=True), dict(step=2),
                        dict(call="1:2"), dict(complete=False), dict(type="reset")):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                read(header, reset, dict(record, **changes), close)
        for packets in [(dict(header, version=2), reset, record, close),
                        (header, dict(reset, ok=False), record, close),
                        (header, reset, close), (header, reset, record, record, close),
                        (header, reset, record), (header, reset, record, close, close)]:
            with self.subTest(packets=packets), self.assertRaises(ValueError):
                read(*packets)

    def test_aborted_process_preserves_counterexample(self):
        with tempfile.TemporaryDirectory() as root:
            file = Path(root) / "crash.py"
            file.write_text(PY.read_text().replace('emit(type="close", run=run, ok=True)',
                                                   'raise RuntimeError("close failed")'))
            result = invoke(3, "verify", file, "--variant", "duplicate-event")
            self.assertIn("adapter exit", result["reason"])
            self.assertEqual(result["first_failure"]["id"], "reserve/v1/INV-1")

    def test_invalid_cli_and_unavailable_runtime(self):
        invoke(2, "prove", PAY, "--goal", "missing")
        invoke(2, "verify", PAY, "--variant", "untrusted")
        invoke(2, "replay", PAY, PAY)
        invoke(2, "validate")
        with patch.object(protocol, "execute", side_effect=OSError("unavailable")):
            result = verify(parse_source(PY))
            self.assertEqual(result["status"], "unknown")
            self.assertEqual(result["observed_steps"], 0)
