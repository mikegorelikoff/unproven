"""One reserve/v1 trace, two clean passes per subject, no verdict transfer."""
from argparse import Namespace
from hashlib import sha256
from uuid import uuid4

from .compare import ASSUMPTIONS, LANGUAGES, _program
from .evidence import fingerprint
from .graph import SCOPE, STORY_FILE, graph
from .graph_rules import ACTIONS, START, STOCK, transition
from .reserve import run_sample, trace_key
from .source import parse_source

REPLAY_STORY = STORY_FILE.with_name("story-model-replay.md")
ACTIONS_BY_NAME = {key + str(n): dict(key=key, units=n) for key, n in ACTIONS}
APP_SCOPE = dict(method="reserve-probe", scope="single trace")
UNAVAILABLE = (ValueError, OSError, RecursionError)


def _state(units):
    return dict(stock=STOCK - sum(units), accepted={k: n for k, n in zip("AB", units) if n})


def _oracle(steps):
    # No row, rule text or observation from the candidate supplies an expected value.
    state, rows = START, []
    for action in steps:
        result = transition(state, **action)
        rows.append(dict(before=_state(state), after=_state(result["after"]),
                         reply=result["reply"], delta=result["emitted"],
                         rule="reserve/v1/" + result["rule"]))
        state = result["after"]
    rules = [dict(kind="ensures", id="reserve/v1/other", predicate="new.Other == old.Other")]
    reference = dict(reason=None, rules=rules, fingerprint=fingerprint([rows, rules]))
    return reference, {trace_key(steps): rows}


def _recheck(path, name, record):
    try:
        if record["inputs"] == _program(parse_source(path), name):
            return
    except UNAVAILABLE:
        pass
    record.update(status="stale", reason="application inputs changed")


def _application(path, name, link, steps, reference, plan):
    record = dict(APP_SCOPE, subject=name, trace_id=link, run=uuid4().hex)
    try:
        source = parse_source(path)
        versions = _program(source, name)
        record["inputs"] = versions
        if versions["runtime"] == "unavailable":
            return dict(record, status="unknown", reason="runtime unavailable")
        result = run_sample(source, "control", reference, plan, [steps])
        record.update(run=result["run"], result=result, status=result["status"], reason=result["reason"])
        if any(r["observation"] is not None and "events_before" not in r["observation"]
               for r in result["records"]):
            record.update(status="unknown", reason="missing events_before")
        _recheck(path, name, record)
    except UNAVAILABLE as error:
        record.update(status="unknown", reason=str(error))
    return record


def _pair(name, runs, link, steps):
    required = SCOPE if name == "graph" else dict(APP_SCOPE, subject=name)
    errors = []
    outcomes = [r["status"] for r in runs]
    if len({r["run"] for r in runs}) != 2:
        errors.append("expected two distinct runs")
    for run in runs:
        if run.get("trace_id") != link or any(run.get(k) != v for k, v in required.items()):
            errors.append("different subject, trace, method or scope")
        if name != "graph" and run["status"] in ("satisfied", "violated"):
            result = run["result"]
            if (result["observer"] != name or result["observed_steps"] != len(steps)
                    or [r["action"] for r in result["records"]] != steps
                    or result["run"] != run["run"] or result["sha256"] != run["inputs"]["source"]):
                errors.append("incomplete or misbound trace")
    status = outcomes[0]
    if "stale" in outcomes or runs[0].get("inputs") != runs[1].get("inputs"):
        status = "stale"
    elif errors or outcomes[0] != outcomes[1]:
        status = "unknown"
        if outcomes[0] != outcomes[1]:
            errors.append("outcomes differ")
    if status == "violated":
        failures = [r["counterexamples"] if name == "graph" else r["result"]["first_failure"] for r in runs]
        if fingerprint(failures[0]) != fingerprint(failures[1]):
            status = "unknown"
            errors.append("counterexamples differ")
    return dict(status=status, outcomes=outcomes, runs=runs, errors=errors,
                repeatable=status in ("satisfied", "violated"), matched=status == "satisfied")


def model_replay(args):
    opts = Namespace(table=args.table, assumptions=args.assumptions, controls=False, check=None, max_edges=None)
    first = graph(opts)
    header = dict(method="model-replay", code_checked=False, ci_eligible=False, local=True,
                  owner_decision=dict(status="pending"))
    witnesses = first.get("counterexamples", [])
    if first["status"] != "satisfied" and not witnesses:
        return dict(header, status=first["status"], reason="no confirmed graph trace", graph=first,
                    executed=False, score=dict(matched=0, total=3))
    trace = witnesses[0]["trace"] if witnesses else ["A1"] * 4
    steps = [ACTIONS_BY_NAME[item].copy() for item in trace]
    reference, plan = _oracle(steps)
    requirements = sha256(REPLAY_STORY.read_bytes()).hexdigest()
    header.update(requirements=requirements, assumptions=list(ASSUMPTIONS))
    link = fingerprint([first["revision"], reference["fingerprint"], steps, requirements, ASSUMPTIONS])
    first["trace_id"] = link
    runs = {name: [] for name in LANGUAGES}
    for _ in range(2):
        for name in LANGUAGES:
            runs[name].append(_application(getattr(args, name), name, link, steps, reference, plan))
    last = graph(opts)
    last.update(trace_id=link)
    if "run" not in last:
        last.update(run=uuid4().hex, status="stale")
    pairs = {"graph": _pair("graph", [first, last], link, steps)}
    for name in LANGUAGES:
        if "inputs" in runs[name][-1]:
            _recheck(getattr(args, name), name, runs[name][-1])
        pairs[name] = _pair(name, runs[name], link, steps)
    if sha256(REPLAY_STORY.read_bytes()).hexdigest() != requirements:
        for pair in pairs.values():
            pair.update(status="stale", matched=False, repeatable=False)
            pair["errors"].append("replay requirements changed")
    statuses = {p["status"] for p in pairs.values()}
    status = next(s for s in ("stale", "unknown", "violated", "satisfied") if s in statuses)
    return dict(header, status=status, trace=trace, steps=steps, trace_id=link, pairs=pairs,
                executed=any("result" in r for group in runs.values() for r in group),
                score=dict(matched=sum(p["matched"] for p in pairs.values()), total=len(pairs)))
