"""Reconstruct cancellation from an ordered journal and an independent final read."""
from .outbox_checks import expected
from .outbox_model import check
from .race_checks import require, reset, same, validate_snapshot

RULE = dict(id="training/cancel/v1", status="training-only",
            before="rollback", after="preserve", unconfirmed="unknown-no-retry")


def _phase(record):
    plan = record["plan"]
    common = {k: plan[k] for k in ("run", "trace", "call", "tx", "step", "key", "units")}

    def packet(kind, **fields):
        return dict(common, type=kind, version=1, **fields)

    initial = reset(plan["run"])
    require(same(record["initial"], initial), "unconfirmed initial state")
    require(same(record["headers"], [
        packet("capabilities", observer="sqlite", observations=["phase", "reply", "staged", "writes"]),
        packet("reset", snapshot=initial)]), "incomplete capabilities or reset")
    events = record["events"]
    require(isinstance(events, list) and len(events) >= 2 and same(events[0], packet("begin")),
            "missing transaction start or staging")
    staged = events[1]
    require(isinstance(staged, dict) and set(staged) == set(packet("staged")) | {"reply", "visits", "writes"}
            and same(staged, packet("staged", reply=staged["reply"], visits=staged["visits"],
                                    writes=staged["writes"])), "wrong staged observation")
    # The reply is an observation to check separately, even when it is JSON null.
    require(isinstance(staged["visits"], list) and isinstance(staged["writes"], dict),
            "invalid staged observations")
    validate_snapshot({name: dict(rows=rows) for name, rows in staged["writes"].items()}, None)
    tail = events[2:]
    if same(tail, [packet("commit-requested"), packet("cancel")]):
        raise ValueError("commit acknowledgment missing, cancellation phase unknown")
    require(record["error"] is None, record["error"] or "worker failure")
    for phase, boundary, kinds in (
        ("before", "rollback", ("cancel", "rollback-ack", "close")),
        ("before", "commit", ("cancel", "commit-requested", "commit-ack", "close")),
        ("after", "commit", ("commit-requested", "commit-ack", "cancel", "close")),
    ):
        if same(tail, [packet(kind) for kind in kinds]):
            require(plan["schedule"] == phase, "observed phase contradicts schedule")
            return phase, boundary, staged
    raise ValueError("incomplete or inconsistent cancellation journal")


def _match(passed, cause):
    return dict(status="satisfied") if passed else dict(status="violated", cause=cause)


def _effect(final, reference, *names):
    missing = [name + ": " + final[name]["reason"] for name in names if "reason" in final[name]]
    if missing:
        return dict(status="unknown", reason=", ".join(missing))
    return _match(all(same(final[name]["rows"], reference[name]) for name in names),
                  "unexpected " + "/".join(names))


def _point(visits, point):
    if point and len(visits) == 1 and isinstance(visits[0], dict):
        visit = visits[0]
        if (same(visit.get("line"), point)
                and all(type(visit.get(k)) is int and visit[k] >= 0 for k in ("debits", "rows"))):
            return check("staged", {"point.Debits": visit["debits"], "point.Rows": visit["rows"]})
    return check("staged", reason="missing or ambiguous staged checkpoint")


def outcome(record, point, changed):
    try:
        phase, boundary, staged = _phase(record)
    except ValueError as error:
        return dict(status="unknown", phase="unknown", boundary="unknown", reason=str(error))
    plan, final = record["plan"], record["final"]
    result = dict(phase=phase, boundary=boundary)
    try:
        validate_snapshot(final, plan["deny_read"])
    except ValueError as error:
        return dict(result, status="unknown", reason=str(error))
    written = expected(plan)
    rollback = RULE[phase] == "rollback"
    wanted = {k: v["rows"] for k, v in reset(plan["run"]).items()} if rollback else written
    checks = dict(staged=_point(staged["visits"], point),
                  writes=_match(same(staged["writes"], written), "unexpected uncommitted writes"),
                  reply=check("reply", {"result.Reserved": staged["reply"] == "reserved"}),
                  boundary=_match(boundary == ("rollback" if rollback else "commit"),
                                  "cancellation ignored"),
                  debit=_effect(final, wanted, "inventory", "debits"),
                  outbox=_effect(final, wanted, "debits", "outbox"))
    statuses = {item["status"] for item in checks.values()}
    if "violated" in statuses:
        return dict(result, checks=checks, status="violated")
    if changed or "unknown" in statuses:
        return dict(result, checks=checks, status="unknown",
                    reason="reference annotations changed" if changed else "incomplete observations")
    return dict(result, checks=checks, status="satisfied")
