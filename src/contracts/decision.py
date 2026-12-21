"""Blind assessment and paired estimates for the closed synthetic exercise."""
from collections import Counter
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from .accept_plan import _read
from .corpus import _change, _fixtures, _service
from .evidence import fingerprint
from .protocol import decode
from .race_checks import require
from .study import (ARMS, COSTS, FIXED, SCOPE, _keys, charges, revision, valid_solution, validate)


def interval(deltas):
    """Exact 2.5/97.5 percentiles over all n**n ordered resamples of the observed pairs."""
    n = len(deltas)
    if not n:
        return None
    frequencies = Counter(deltas)
    sums = {0: 1}
    for _ in range(n):
        following = Counter()
        for total, count in sums.items():
            for value, multiplicity in frequencies.items():
                following[total + value] += count * multiplicity
        sums = following
    quantiles = []
    cumulative = 0
    for total, count in sorted(sums.items()):
        cumulative += count
        while len(quantiles) < 2 and cumulative * 40 >= (1, 39)[len(quantiles)] * n**n:
            quantiles.append(100 * total / n)
    return quantiles


def summarize(pairs, plan):
    limits = plan["limits"]
    groups = {}
    reasons = []
    n = len(pairs)
    if not n:
        reasons.append("empty")
    if n != plan["pairs"]:
        reasons.append("incomplete")
    for arm in ARMS:
        sessions = [pair[arm] for pair in pairs]
        successes = sum(s["passed"] for s in sessions)
        costs = {name: sum(s["costs"][name] for s in sessions) for name in COSTS}
        total = sum(costs.values())
        groups[arm] = dict(assigned=n, successes=successes, unsuccessful=n-successes,
                           rate_pct=100*successes/n if n else None,
                           false_closures=sum(s["false_closure"] for s in sessions),
                           regressions=dict(Counter(r for s in sessions for r in s["regressions"])),
                           elapsed_ns=sum(s["elapsed_ns"] for s in sessions),
                           costs=costs, total=total, cost_per_success=total/successes if successes else None)
    if any(sum(s["costs"].values()) > limits["session_units"] for p in pairs for s in p.values()):
        reasons.append("session budget")
    if sum(g["total"] for g in groups.values()) > limits["series_units"]:
        reasons.append("series budget")
    deltas = [row["contracts"]["passed"] - row["baseline"]["passed"] for row in pairs]
    bounds = interval(deltas)
    if n and 100 * sum(deltas) < plan["threshold_pp"] * n:
        reasons.append("threshold")
    if bounds and bounds[0] <= 0:
        reasons.append("interval")
    return dict(pairs=n, groups=groups, difference_pp=100*sum(deltas)/n if n else None,
                threshold_pp=plan["threshold_pp"], interval=plan["interval"], interval_pp=bounds,
                paired_differences=deltas, reasons=reasons, decision="stop" if reasons else "training_only_met")


EDITS = {"retry": "duplicate-event", "overlap": "stale-read", "cancel": "ignore-before"}


def hidden_runs(examples):
    """Run each allowed edit once per case. Scripts and observers come only from the fixed corpus."""
    runs = {}
    with TemporaryDirectory() as directory:
        root = Path(directory)
        _fixtures(examples, root)
        for case, edit in [("rule-change", "reserved"), *EDITS.items()]:
            runs[case] = {}
            for defect in (False, True):
                if case == "rule-change":
                    version, status, observations = _change(root, defect)
                    selected = edit if defect else "conflict"
                else:
                    version, status, observations = _service(root, case, defect)
                    selected = edit if defect else "control"
                runs[case][selected] = dict(method="bounded-samples", revision=version,
                                            status=status, observations=observations)
        _fixtures(root)
    return runs


def passed(checks, plan):
    return (plan["method"] == "bounded-samples" and set(checks) == set(FIXED["hidden"])
            and all(c["method"] == plan["method"] and c["status"] == "satisfied"
                    for c in checks.values()))


def _token(value):
    return type(value) is str and re.fullmatch("[0-9a-f]{32}", value)


def grade(blind, plan, runs):
    """No access to pair keys, group labels, spending, session times or assignment order."""
    _keys(blind, ("submissions",))
    rows = blind["submissions"]
    require(type(rows) is list and 0 < len(rows) <= 40, "incomplete submissions")
    grades = {}
    for item in rows:
        _keys(item, ("id", "solution"))
        token, solution = item["id"], item["solution"]
        require(_token(token) and token not in grades, "invalid submission id")
        if solution is None:
            grades[token] = dict(submitted=False, passed=False, regressions=[], false_closure=False, checks={})
            continue
        require(valid_solution(solution), "unexpected submission")
        checks = {}
        for case in plan["hidden"]:
            choices = runs[case]
            service = solution["service"]
            if case == "rule-change":
                selected = solution["reply"]
            else:
                selected = service if service == EDITS[case] else "control"
            require(selected in choices, "missing observation for selected edit")
            checks[case] = choices[selected]
        ok = passed(checks, plan)
        grades[token] = dict(submitted=True, reserved=solution["reply"] == "reserved", passed=ok,
                             false_closure=solution["claimed_ready"] and not ok,
                             regressions=[k for k, c in checks.items() if c["status"] == "violated"],
                             checks={k: c["revision"] for k, c in checks.items()})
    return grades


def join(pairs, grades, plan):
    require(type(pairs) is list and len(pairs) == plan["pairs"], "incomplete assignment")
    remaining = grades.copy()
    seen, joined = set(), []
    for pair in pairs:
        _keys(pair, ("pair", "order"))
        require(_token(pair["pair"]) and pair["pair"] not in seen, "invalid pair")
        seen.add(pair["pair"])
        row = {}
        require(type(pair["order"]) is list and len(pair["order"]) == 2, "incomplete order")
        for record in pair["order"]:
            _keys(record, ("id", "arm", "outcome", "elapsed_ns", "costs", "prompt"))
            token, arm, outcome = record["id"], record["arm"], record["outcome"]
            require(_token(token) and token in remaining and arm in ARMS and arm not in row,
                    "invalid or repeated assignment")
            mark = remaining.pop(token)
            require(outcome in ("submitted", "timeout", "error", "skipped")
                    and mark["submitted"] == (outcome == "submitted"), "inconsistent outcome")
            expected = charges(outcome, plan["series"], mark.get("reserved", False))
            require(fingerprint(record["costs"]) == fingerprint(expected), "inconsistent costs")
            require(type(record["elapsed_ns"]) is int and record["elapsed_ns"] >= 0, "invalid elapsed time")
            row[arm] = dict(mark, costs=record["costs"], elapsed_ns=record["elapsed_ns"])
        joined.append(row)
    require(not remaining, "unassigned submissions")
    return joined


def score(args):
    scope = dict(SCOPE, method="blind-paired-study", scope="local scripted responses and bounded E04 schedules")
    bundle = args.store / "bundle"

    def stop(status, reason):
        return dict(scope, status=status, decision="stop", reasons=[reason], difference_pp=None, interval_pp=None)

    try:
        try:
            plan = decode(_read(args.plan))
            validate(plan)
            initial = revision(args.examples, plan)
        except ValueError as error:
            return stop("stale", str(error))
        blind = decode(_read(bundle / "blind.json"))
        runs = hidden_runs(args.examples)
        grades = grade(blind, plan, runs)
        sealed = fingerprint(grades)
        # Disclosure starts here. The original receipt must be supplied separately.
        key = decode(_read(bundle / "key.json"))
        require(fingerprint(dict(blind=blind, key=key)) == args.digest, "receipt mismatch")
        try:
            current = revision(args.examples, decode(_read(args.plan)))
        except ValueError as error:
            return stop("stale", str(error))
        if (key["stale"] is not False or key["revision"] != initial or fingerprint(key["plan"]) != initial["plan"]
                or key["baseline"]["revision"] != initial["e02"] or current != initial):
            return stop("stale", "study inputs changed")
        require(key["baseline"]["blind"]["outcome"] == "passed", "E02 baseline unavailable")
        joined = join(key["pairs"], grades, plan)
        result = summarize(joined, plan)
        require(fingerprint(grades) == sealed, "blind grades changed")
        return dict(scope, status="valid", revision=initial, digest=args.digest, blind_digest=sealed,
                    grades=grades, checks=runs, **result)
    except (OSError, ValueError, RecursionError, KeyError, TypeError, IndexError) as error:
        return stop("unknown", str(error) or "missing evidence")
