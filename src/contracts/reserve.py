"""Pair observed reserve calls with transitions of an independent expansion."""
import os
from uuid import uuid4

from . import protocol
from .expand import KEYS
from .predicate import parse
from .samples import RESERVE

FIELDS = ("before", "reply", "after", "delta")


def environment():
    # Keep arbitrary caller settings and secrets out of the replayable adapters.
    return {"PATH": os.environ.get("PATH", os.defpath)}


def _key(state, action):
    return (state["stock"], state["accepted"].get("A"), state["accepted"].get("B"),
            action["key"], action["units"])


def expectations(reference):
    """Walk only the candidate table. Never feed an observed state back into it."""
    table = {_key(row["before"], row["action"]): row for row in reference["table"]}
    plan = {}
    for steps in RESERVE.traces:
        state = reference["profile"]["initial"]
        rows = []
        for action in steps:
            if state is None:
                rows.append(dict(status="unknown", reason="previous transition unavailable", action=action))
                continue
            row = table.get(_key(state, action))
            if row is None or row["status"] != "valid":
                rows.append(dict(status="unknown", before=state, action=action,
                                 reason=row["reason"] if row else "missing reference transition"))
                state = None
                continue
            rows.append({k: row[k] for k in (*FIELDS, "status", "rule", "clause_revision")})
            state = row["after"]
        plan[trace_key(steps)] = rows
    return plan


def trace_key(steps):
    return tuple((a["key"], a["units"]) for a in steps)


def _snapshot(facts, prefix, key):
    other = "B" if key == "A" else "A"
    names = [prefix + "." + name for name in ("Stock", "Units", "Other")]
    for name in names:
        if not isinstance(facts, dict) or type(facts.get(name)) is not int:
            raise ValueError(f"missing or mistyped: {name}")
    stock, units, opposite = (facts[name] for name in names)
    return dict(stock=stock, accepted={k: v for k, v in ((key, units), (other, opposite)) if v})


def _events(packet, journal):
    events, delta = packet.get("events"), packet.get("delta")
    if journal is None:
        raise ValueError("previous journal unavailable")
    if "events_before" in packet and packet["events_before"] != journal:
        raise ValueError("inconsistent journal before snapshot")
    if not isinstance(events, list) or not all(isinstance(k, str) for k in events):
        raise ValueError("missing or invalid journal")
    if events[:len(journal)] != journal:
        raise ValueError("broken journal prefix")
    if not isinstance(delta, list) or events[len(journal):] != delta:
        raise ValueError("missing or inconsistent journal delta")
    return delta


def _project(packet, action, previous, journal, step):
    """An unreliable journal cannot invalidate an independently observed reply."""
    actual, unavailable = {}, {}
    for field, prefix in (("before", "old"), ("after", "new")):
        try:
            actual[field] = _snapshot(packet.get("facts"), prefix, action["key"])
        except ValueError as error:
            unavailable[field] = str(error)
    if step > 1 and previous is None:
        unavailable["before"] = "previous state unavailable"
    elif previous is not None and actual.get("before") != previous:
        unavailable.setdefault("before", "state discontinuity")
    if "before" in unavailable:
        return actual, dict.fromkeys(FIELDS, unavailable["before"])
    reply = packet.get("reply")
    if isinstance(reply, str) and reply in RESERVE.reply_codes:
        actual["reply"] = reply
    else:
        unavailable["reply"] = "missing or unrecognized reply"
    try:
        actual["delta"] = _events(packet, journal)
    except ValueError as error:
        unavailable["delta"] = str(error)
    return actual, unavailable


def _obligation(record, field, conditions):
    """A shared promise can constrain a field the selected case never mentions."""
    action, actual = record["action"], record["actual"]
    facts = {name: value for name, value in record["observation"]["facts"].items()
             if name in RESERVE.fields and type(value) is int}
    facts.update(KEYS, first=record["step"] == 1)
    facts.update({"req.Key": KEYS[action["key"]], "req.Units": action["units"]})
    if "reply" in actual:
        facts["result.Reply"] = RESERVE.reply_codes[actual["reply"]]
    if "delta" in actual:
        facts["effects.Count"] = len(actual["delta"])
        facts["effects.SameKey"] = all(k == action["key"] for k in actual["delta"])
    prefix = {"before": "old.", "reply": "result.", "after": "new.", "delta": "effects."}[field]
    for rule_id, expr in conditions:
        if (any(n.startswith(prefix) for n in expr.names) and expr.names <= facts.keys()
                and not expr.evaluate(facts)):
            return rule_id
    return record["expected"]["rule"]


def _difference(record, field, steps, conditions):
    step, row = record["step"], record["expected"]
    expected, observed = row[field], record["actual"][field]
    cause = field + " mismatch"
    action = record["action"]
    if (field == "delta" and expected == [] and observed == [action["key"]]
            and row["before"]["accepted"].get(action["key"]) == action["units"]
            and action["key"] in record["observation"]["events"][:-1]):
        cause = "duplicate-event"
    if field == "reply" and expected == "conflict" and observed == "reserved":
        cause = "ignore-conflict"
    return dict(trace=record["trace"], step=step, steps=steps[:step],
                id=_obligation(record, field, conditions),
                cause=cause, field=field, expected=expected, observed=observed)


def _discard_repeated(raw, run, packets):
    # A second response can arrive after the first was yielded. On a broken
    # stream invalidate conflicting calls without losing unrelated evidence.
    seen = set()
    for line in raw.split(b"\n"):
        try:
            packet = protocol.decode(line)
        except (ValueError, RecursionError):
            continue
        trace, step = packet.get("trace"), packet.get("step")
        if (packet.get("type") == "observe" and packet.get("run") == run
                and type(trace) is int and type(step) is int and packet.get("call") == f"{trace}:{step}"):
            if (trace, step) in seen:
                packets.pop((trace, step), None)
            seen.add((trace, step))


def _collect(source, run, variant, traces):
    packets = {}
    failure = None
    try:
        raw, failure = protocol.execute(source, run, variant, traces, environment=environment())
        for trace, step, _, packet in protocol.observations(raw, run, source.language, traces):
            packets[trace, step] = packet
    except (OSError, ValueError, RecursionError) as error:
        failure = failure or f"observation unavailable: {error}"
        if packets:
            _discard_repeated(raw, run, packets)
    return packets, failure


def run_sample(source, variant, reference, plan, traces):
    run = uuid4().hex
    packets, failure = _collect(source, run, variant, traces)
    return dict(run=run, variant=variant, observer=source.language, execution_error=failure,
                reference=reference["fingerprint"], sha256=source.digest,
                **assess(reference, plan, traces, packets, failure))


def assess(reference, plan, traces, packets, failure):
    """Assess live or saved observations against the independently expanded plan."""
    records, failures = [], {}
    unknown = set()
    reason = failure or reference["reason"]
    conditions = [(r["id"], parse(r["predicate"])) for r in reference["rules"]
                  if r["kind"] in ("requires", "ensures")]
    for trace, steps in enumerate(traces, 1):
        previous, journal = None, []
        for step, (action, expected) in enumerate(zip(steps, plan[trace_key(steps)], strict=True), 1):
            packet = packets.get((trace, step))
            if packet is None:
                actual, unavailable = {}, dict.fromkeys(FIELDS, failure or "missing observation")
            else:
                actual, unavailable = _project(packet, action, previous, journal, step)
            previous = actual.get("after") if "after" not in unavailable else None
            journal = packet["events"] if "delta" in actual else None
            checks = {}
            record = dict(trace=trace, step=step, action=action, expected=expected,
                          observation=packet, actual=actual, checks=checks)
            records.append(record)
            for field in FIELDS:
                issue = expected.get("reason") or unavailable.get(field)
                if issue:
                    checks[field] = dict(status="unknown", reason=issue)
                    reason = reason or issue
                    unknown.add(trace)
                elif actual[field] != expected[field]:
                    checks[field] = dict(status="violated")
                    if trace not in failures:
                        failures[trace] = _difference(record, field, steps, conditions)
                else:
                    checks[field] = dict(status="satisfied")
    first = min(failures.values(), key=lambda item: item["step"], default=None)
    status = "unknown" if reason else "violated" if first else "satisfied"
    return dict(status=status, reason=reason,
                traces=len(traces), steps=len(records), observed_steps=len(packets),
                completed_traces=len(traces) - len(unknown), unknown_traces=len(unknown),
                failed_traces=len(failures), first_failure=first,
                failures=list(failures.values()), records=records)
