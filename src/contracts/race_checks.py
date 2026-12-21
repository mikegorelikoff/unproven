"""Reconstruct the observed serialization order from a bounded A1/A1 journal."""
import re

from .evidence import fingerprint
from .outbox_checks import evaluate, summarize
from .outbox_model import check

SCHEDULES = ("overlap", "overlap", "sequential")
METHOD = "sqlite-race"
EVIDENCE = "bounded-samples"
SCOPE = "reserve/v1 A1,A1"
TABLES = {
    "inventory": {"run": str, "stock": int},
    "debits": {"id": int, "run": str, "key": str, "units": int, "call": str, "tx": str},
    "outbox": {"id": int, "run": str, "key": str, "call": str, "tx": str, "debit_tx": str},
}


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def same(left, right):
    # JSON booleans are distinct from numeric counters, including in archived rows.
    return fingerprint(left) == fingerprint(right)


def reset(run):
    return dict(inventory=dict(rows=[dict(run=run, stock=3)]), debits=dict(rows=[]), outbox=dict(rows=[]))


def validate_snapshot(snapshot, deny):
    require(isinstance(snapshot, dict) and snapshot.keys() == TABLES.keys(), "missing table")
    for name, columns in TABLES.items():
        table = snapshot[name]
        require(isinstance(table, dict), "invalid observation")
        if set(table) == {"reason"}:
            require(isinstance(table["reason"], str) and table["reason"], "missing observation reason")
            continue
        require(deny not in (name, "all"), "unexpected observation of disabled table")
        require(set(table) == {"rows"} and isinstance(table["rows"], list), "missing rows")
        for row in table["rows"]:
            require(isinstance(row, dict) and row.keys() == columns.keys() and
                    all(type(row[k]) is t for k, t in columns.items()), "invalid " + name + " row")


def check_plan(plan, schedule, inputs, revision, used):
    require(plan["schedule"] == schedule and plan["method"] == EVIDENCE and plan["scope"] == SCOPE,
            "wrong method or scope")
    require(plan["revision"] == revision, "changed run revision")
    for field in ("deny_read", "delay_ms", "variant"):
        require(same(plan[field], inputs[field]), "changed " + field)
    ids = [plan["run"], plan["trace"]]
    require(isinstance(plan["calls"], list) and len(plan["calls"]) == 2, "expected two calls")
    for step, call in enumerate(plan["calls"], 1):
        ids.extend((call["tx"], call["call"]))
        require(same(call, dict(tx=call["tx"], call=call["call"], step=step, key="A", units=1)),
                "wrong reservation request")
    for identifier in ids:
        require(isinstance(identifier, str) and re.fullmatch("[0-9a-f]{32}", identifier)
                and identifier not in used, "missing or repeated identifier")
        used.add(identifier)


def _check_read(event, before):
    require(type(event.get("occupied")) is bool, "missing read result")
    if "rows" in before["debits"]:
        occupied = any(row["run"] == event["run"] and row["key"] == "A"
                       for row in before["debits"]["rows"])
        require(event["occupied"] == occupied, "key read disagrees with prior debit")


def _journal(record, point, steps):
    plan = record["plan"]
    overlap = plan["schedule"] == "overlap"
    participants = plan["calls"]
    states = ["start", "start"]
    released = False
    active = None
    before = record["initial"]
    first = None
    require(same(before, reset(plan["run"])), "unconfirmed initial state")
    header = dict(version=1, run=plan["run"], trace=plan["trace"])
    require(same(record["headers"], [
        dict(header, type="capabilities", observer="sqlite",
             observations=["schedule", "reply", "staged", "inventory", "debits", "outbox"]),
        dict(header, type="reset", snapshot=before),
    ]), "missing or incompatible capabilities or reset")
    for pos, event in enumerate(record["events"], 1):
        require(isinstance(event, dict) and event.get("run") == plan["run"] and
                same(event.get("version"), 1) and
                event.get("trace") == plan["trace"] and same(event.get("position"), pos),
                "missing or miscorrelated event at position " + str(pos))
        phase = event.get("phase")
        if phase == "release":
            require(overlap and not released and states == ["read", "read"] and
                    same(event.get("participants"), participants), "unconfirmed shared barrier")
            released = True
            continue
        step = event.get("step")
        require(type(step) is int and step in (1, 2), "invalid call number")
        index = step - 1
        call = participants[index]
        require(all(same(event.get(k), v) for k, v in call.items()), "wrong call or transaction")
        prior = states[index]
        if phase == "error":
            raise ValueError(str(event.get("reason") or "worker stopped"))
        if phase == "read":
            require(prior == "start" and (overlap or step == 1 or states[0] == "close"),
                    "unexpected key read")
            _check_read(event, before)
        elif phase == "locked":
            require(prior == "read" and active is None and (not overlap or released),
                    "lock without completed read and release")
            _check_read(event, before)
            active = step
        elif phase == "commit":
            require(prior == "locked" and active == step, "commit without matching lock")
            require("reply" in event and isinstance(event.get("visits"), list), "missing reply or visits")
            for visit in event["visits"]:
                require(isinstance(visit, dict) and all(type(visit.get(k)) is int and visit[k] >= 0
                        for k in ("line", "debits", "rows")), "invalid checkpoint")
            after = event.get("snapshot")
            validate_snapshot(after, plan["deny_read"])
            # The sequential oracle takes the position in commit order, not the caller's slot.
            request = dict(call, run=plan["run"], trace=plan["trace"], step=len(steps) + 1)
            first = first or request
            item = evaluate(request, first, point, dict(event, barrier="committed"), before, after)
            item.update(step=step, order=request["step"])
            steps.append(item)
            before, active = after, None
        elif phase == "close":
            require(prior == "commit", "close without matching commit")
        else:
            raise ValueError("unrecognized schedule phase")
        states[index] = phase
    require(record["error"] is None, record["error"] or "worker failure")
    require(states == ["close", "close"], "missing completion for one or both calls")


def _reconcile(final, last):
    """Keep schedule evidence independent of the last, read-only table observations."""
    for name in TABLES:
        table = final.get(name) if isinstance(final, dict) else None
        if same(table, last["snapshot"][name]):
            continue
        reason = "final observation unavailable or inconsistent: " + name
        if isinstance(table, dict) and table.get("reason"):
            reason += " (" + str(table["reason"]) + ")"
        checks = last["checks"]
        if name in ("inventory", "debits"):
            checks["debit"] = check("debit", reason=reason)
        if name in ("outbox", "debits"):
            rule = "INV-1" if "INV-1" in checks else "REQ-1"
            checks[rule] = check(rule, reason=reason)


def _extras(steps, final):
    if not steps:
        return []
    first = steps[0]
    original = first["snapshot"]["debits"].get("rows", [])
    if len(original) != 1 or original[0]["tx"] != first["tx"]:
        return []
    rows = final.get("debits", {}).get("rows", [])
    if len(rows) < 2 or not any(r["tx"] == first["tx"] for r in rows):
        return []
    return [r["tx"] for r in rows if r["tx"] != first["tx"]
            and r["run"] == first["run"] and r["key"] == first["key"]]


def outcome(record, point, changed):
    steps = []
    reason = None
    try:
        _journal(record, point, steps)
    except ValueError as error:
        reason = str(error)
    control = record["plan"]["schedule"] == "sequential"
    if reason or control:
        overlap = dict(status="unknown", reason=reason or "sequential control")
    else:
        overlap = dict(status="satisfied")
    result = dict(steps=steps, overlap=overlap, order=[s["call"] for s in steps])
    if len(steps) == 2:
        _reconcile(record["final"], steps[-1])
    try:
        validate_snapshot(record["final"], record["plan"]["deny_read"])
        extra = _extras(steps, record["final"])
        if extra:
            result.update(cause="extra-debit", extra_transactions=extra)
    except ValueError as error:
        reason = reason or str(error)
    if reason:
        return dict(result, status="unknown", reason=reason)
    status = summarize(steps, changed)
    if status == "unknown":
        result["reason"] = "reference annotations changed" if changed else "incomplete observations"
    return dict(result, status=status)
