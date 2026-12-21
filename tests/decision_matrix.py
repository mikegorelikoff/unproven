"""Cross-check paired outcomes from the installed CLI with an independent multinomial count."""
from collections import Counter
import json
import shutil
from math import comb
from pathlib import Path
import tempfile

from study_matrix import EXAMPLES, PLAN, digest, invoke, start


def bounds(deltas):
    n = len(deltas)
    pos, neg, zero = (deltas.count(i) for i in (1, -1, 0))
    counts = Counter()
    for a in range(n+1):
        for b in range(n-a+1):
            counts[a-b] += comb(n, a)*comb(n-a, b)*pos**a*neg**b*zero**(n-a-b)
    assert sum(counts.values()) == n**n
    return [100 * next(v for v in sorted(counts)
                       if 40*sum(weight for k,weight in counts.items() if k <= v) >= q*n**n)/n
            for q in (1,39)]


def verify(work):
    evidence = {}
    for name, plan in [("control", PLAN), ("cost-control", dict(PLAN, series="cost-control")),
                       ("interruptions", dict(PLAN, pairs=3, series="interruptions"))]:
        receipt = start(work, plan, name)
        file = work / (name + ".json")
        store = work / name
        command = ["score", file, "--examples", EXAMPLES, "--store", store, "--digest", receipt["digest"]]
        result = invoke(work, *command)
        expected = "training_only_met" if name == "cost-control" else "stop"
        assert result["decision"] == expected and result["owner_decision"]["status"] == "pending"
        assert not result["ci_eligible"] and not result["okr_measured"] and not result["code_checked"]
        assert result["synthetic"] and result["paid_calls"] == 0
        assert result["blind_digest"] == digest(result["grades"])
        assert result["revision"] == receipt["revision"]
        blind, key = store / receipt["blind"], store / receipt["private_key"]
        data = json.loads(blind.read_bytes())
        solutions = {s["id"]:s["solution"] for s in reversed(data["submissions"])}
        pairs = json.loads(key.read_bytes())["pairs"]
        checks = result["checks"]
        assert set(checks) == {"rule-change", "retry", "overlap", "cancel"}
        for variant in ["conflict","reserved"]:
            assert [step["replies"] for step in checks["rule-change"][variant]["observations"]] == [
                ["insufficient", variant]]*2
        for variant, count in (("control",1),("duplicate-event",2)):
            assert checks["retry"][variant]["observations"][-1]["outbox"] == count
        for variant, count in (("control",1),("stale-read",2)):
            assert [s["debits"] for s in checks["overlap"][variant]["observations"]] == [count,count,1]
        for variant, count in (("control",0),("ignore-before",1)):
            assert [s["debits"] for s in checks["cancel"][variant]["observations"]] == [count,1]
        deltas = []
        for pair in pairs:
            passed = {}
            for row in pair["order"]:
                token = row["id"]
                value = solutions.pop(token)
                ok = bool(value and value["reply"] == "conflict" and value["service"] == "control")
                if name == "cost-control":
                    execution = 5 if value["reply"] == "reserved" else 4
                    assert row["costs"] == dict(preparation=2, execution=execution,
                                                review=7-execution, maintenance=1)
                mark = result["grades"][token]
                assert mark["passed"] == ok and mark["false_closure"] == (value is not None and not ok)
                assert len(mark["checks"]) == (4 if value else 0)
                passed[row["arm"]] = ok
            deltas.append(passed["contracts"]-passed["baseline"])
        assert not solutions and result["paired_differences"] == deltas
        assert result["interval_pp"] == bounds(deltas)
        assert result["difference_pp"] == 100 * sum(deltas)/len(deltas)
        groups = result["groups"]
        if name == "control":
            assert result["reasons"] == ["interval"] and result["difference_pp"] == 10
            assert Counter(deltas) == {-1:2, 0:14, 1:4}
            for arm, count in (("contracts",14), ("baseline",12)):
                assert groups[arm]["successes"] == count and groups[arm]["false_closures"] == 20-count
                assert groups[arm]["cost_per_success"] == 200/count
        elif name == "cost-control":
            for arm, count in (("contracts",10), ("baseline",0)):
                assert groups[arm]["costs"] == dict(preparation=40, execution=90, review=50, maintenance=20)
                assert groups[arm]["successes"] == count and groups[arm]["total"] == 200
                assert groups[arm]["cost_per_success"] == (20 if count else None)
        else:
            assert groups["contracts"]["assigned"] == groups["contracts"]["unsuccessful"] == 3
            assert groups["contracts"]["cost_per_success"] is None and groups["contracts"]["total"] == 23
        for group in groups.values():
            assert group.pop("elapsed_ns") > 0
        evidence[name] = {k:v for k,v in result.items() if k not in ("grades","checks","digest","blind_digest")}
        if name != "control":
            continue
        file.write_text(json.dumps(dict(plan, threshold_pp=20)))
        stale = invoke(work, *command, code=4)
        assert stale["decision"] == "stop" and stale["difference_pp"] is None
        file.write_text(json.dumps(dict(plan, pairs=19)))
        invalid_size = invoke(work, *command, code=4)
        assert invalid_size["decision"] == "stop" and invalid_size["interval_pp"] is None
        file.write_text(json.dumps(dict(plan, pairs=3, series="interruptions")))
        resized = invoke(work, *command, code=4)
        assert resized["decision"] == "stop"
        file.write_text(json.dumps(plan))
        changed = work / "changed"
        for folder in ("outbox","acceptance","change"):
            shutil.copytree(EXAMPLES / folder, changed / folder)
        (changed / "outbox/reserve.py").write_text("raise RuntimeError('must never execute')")
        changed_result = invoke(work, *[changed if a==EXAMPLES else a for a in command], code=4)
        assert changed_result["decision"] == "stop"
        data["submissions"][0]["solution"]["claimed_ready"] = False
        blind.write_text(json.dumps(data))
        edited = invoke(work, *command, code=3)
        assert edited["decision"] == "stop" and edited["reasons"] == ["receipt mismatch"]
        data["submissions"].pop()
        blind.write_text(json.dumps(data))
        missing = invoke(work, *command, code=3)
        assert missing["decision"] == "stop" and missing["interval_pp"] is None
        evidence["refusals"] = dict(edited=edited["status"], changed=stale["status"], missing=missing["status"],
                                     changed_fixture=changed_result["status"], resized=resized["status"],
                                     invalid_size=invalid_size["status"])
    return evidence


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        print(json.dumps(verify(Path(directory)), indent=2))
