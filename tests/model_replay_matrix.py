"""End-to-end reserve replay on disposable local implementations."""
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
TABLE = ROOT / "examples/reserve/graph.json"
SAMPLES = ROOT / "examples/reserve"
CLI = Path(sys.executable).with_name("contracts")
PY = (SAMPLES / "reserve.py").read_text()
TS = (SAMPLES / "reserve.ts").read_text()
HIDDEN_PY = PY.replace('    if key in state["accepted"]:', '    state["calls"] = state.get("calls", 0) + 1\n'
                       '    if key in state["accepted"]:').replace('if variant == "duplicate-event":',
                                                                  'if state["calls"] == 4:')
HIDDEN_TS = TS.replace("// @contract", "let calls = 0\n// @contract").replace(
    "  const prior = state.accepted", "  calls++\n  const prior = state.accepted").replace(
        "if (variant === 'duplicate-event')", "if (calls === 4)")


def verify(work):
    graph, py, ts = (work / f for f in ("table.json", "reserve.py", "reserve.ts"))
    outcomes = {}

    def run(case, code, subject=None, python=PY, typescript=TS, raw=TABLE.read_bytes(), offline=False):
        graph.write_bytes(raw)
        py.write_text(python)
        ts.write_text(typescript)
        before = {p: p.read_bytes() for p in work.iterdir()}
        env = dict(os.environ, PATH=str(work)) if offline else None
        result = subprocess.run([CLI, "model-replay", graph, "--python", py, "--typescript", ts],
                                cwd=work, capture_output=True, timeout=30, env=env)
        assert not result.stderr and result.returncode == code, (result.stderr, result.stdout[-500:])
        assert before == {p: p.read_bytes() for p in work.iterdir()}
        value = json.loads(result.stdout)
        assert value["executed"] and not value["code_checked"] and not value["ci_eligible"]
        pairs = value["pairs"]
        assert set(pairs) == {"graph", "python", "typescript"}
        assert value["score"] == dict(matched=3-int(subject is not None), total=3)
        assert len({r["run"] for pair in pairs.values() for r in pair["runs"]}) == 6
        for name, pair in pairs.items():
            status = ("violated" if code == 1 else "unknown") if name == subject else "satisfied"
            assert pair["status"] == status and pair["outcomes"] == [status, status]
            assert pair["matched"] == (status == "satisfied")
            assert pair["repeatable"] == (status != "unknown")
            for r in pair["runs"]:
                assert r["subject"] == name and r["trace_id"] == value["trace_id"]
                if status == "unknown":
                    assert r["reason"]
                if name == "graph":
                    assert r["method"] == "finite-graph"
                elif status != "unknown":
                    assert r["method"] == "reserve-probe" and r["scope"] == "single trace"
                    rows = r["result"]["records"]
                    assert len(rows) == len(value["trace"])
                    expected = [["A"]] + [[] for _ in rows[1:]]
                    if status == "violated":
                        failure = r["result"]["first_failure"]
                        assert (failure["step"], failure["cause"], failure["id"]) == (4, "duplicate-event", "reserve/v1/INV-1")
                        expected[-1] = ["A"]
                    assert [row["observation"]["delta"] for row in rows] == expected
                    assert all(r["observation"]["reply"] == "reserved" for r in rows)
                    assert all(r["observation"]["facts"]["new.Stock"] == 2 for r in rows)
        outcomes[case] = dict(trace=value["trace"], score=value["score"],
                              subjects={k: p["status"] for k, p in pairs.items()},
                              runs={k: [{f: r.get(f) for f in ("method", "scope", "status", "reason")}
                                        for r in p["runs"]] for k, p in pairs.items()})
        return value

    normal = run("control", 0)
    data = json.loads(TABLE.read_bytes())
    next(r for r in data["transitions"] if r["before"] == [1, 0] and r["rule"] == "INV-1")["emitted"] = ["A"]
    changed = run("model", 1, "graph", raw=json.dumps(data).encode())
    assert changed["trace"] == ["A1", "A1"]
    for lang in ("python", "typescript"):
        altered = run("hidden-" + lang, 1, lang, **{lang: HIDDEN_PY if lang == "python" else HIDDEN_TS})
        assert altered["trace"] == ["A1"] * 4
        before, after = [item["pairs"][lang]["runs"][0]["inputs"] for item in (normal, altered)]
        assert before["rules"] == after["rules"] and before["implementation"] != after["implementation"]
    run("without-runtime", 3, "typescript", offline=True)
    run("reset", 3, "python", python=PY.replace('emit(type="reset"', 'dict(type="reset"'))
    run("close", 3, "typescript", typescript=TS.replace("emit({ type: 'close', run, ok: true })", ""))
    run("barrier", 3, "python", python=PY.replace("complete=True", "complete=step != 4"))
    run("truncated", 3, "python", python=PY.replace('            emit(**observation)',
                                                     '            if step < 4: emit(**observation)'))
    return dict(local=True, code_checked=False, ci_eligible=False, cases=outcomes,
                table=sha256(TABLE.read_bytes()).hexdigest(), inputs_unchanged=True,
                requirements=normal["requirements"], assumptions=normal["assumptions"],
                programs={k: normal["pairs"][k]["runs"][0]["inputs"] for k in ("python", "typescript")})


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as work:
        print(json.dumps(verify(Path(work)), indent=2))
