"""Join observations to the planned calls. Never infer a commit from a reply."""
from .outbox_model import check


def expected(first):
    linkage = {k: first[k] for k in ("run", "key", "tx", "call")}
    return dict(inventory=[dict(run=first["run"], stock=2)],
                debits=[dict(linkage, id=1, units=1)],
                outbox=[dict(linkage, id=1, debit_tx=first["tx"])])


def _missing(snapshot, *tables):
    return ", ".join(f"{name}: {snapshot[name]['reason']}" for name in tables
                     if "reason" in snapshot[name])


def event_rule(before, request):
    if before and "rows" in before["debits"]:
        return "INV-1" if before["debits"]["rows"] else "REQ-1"
    return "REQ-1" if request["step"] == 1 else "INV-1"


def persistence(before, snapshot, first, request):
    name = event_rule(before, request)
    repeat = name == "INV-1"
    reference = expected(first if repeat else request)
    missing = _missing(before, "inventory", "debits") or _missing(snapshot, "inventory", "debits")
    if missing:
        debit = check("debit", reason=missing)
    else:
        inventory = snapshot["inventory"]["rows"]
        debits = snapshot["debits"]["rows"]
        linked = inventory == reference["inventory"] and debits == reference["debits"]
        if repeat:
            linked = linked and all(before[t] == snapshot[t] for t in ("inventory", "debits"))
        debit = check("debit", {"state.Stock": inventory[0]["stock"] if len(inventory) == 1 else None,
                                "state.Debits": len(debits), "state.Linked": linked},
                      cause="unexpected-debit-state")
    missing = _missing(before, "debits", "outbox") or _missing(snapshot, "debits", "outbox")
    if missing:
        return debit, check(name, reason=missing)
    prior = before["outbox"]["rows"]
    rows = snapshot["outbox"]["rows"]
    linked = (snapshot["debits"]["rows"] == reference["debits"] and rows == reference["outbox"])
    inserted = [row for row in rows if row not in prior]
    extras = [row for row in inserted if row not in reference["outbox"]]
    duplicate = (rows[:1] == reference["outbox"] and
                 any(all(row[k] == request[k] for k in ("run", "key", "call", "tx"))
                     and row["debit_tx"] == reference["debits"][0]["tx"] for row in extras))
    previous_debits = before["debits"]["rows"]
    if repeat and previous_debits != reference["debits"]:
        return debit, check(name, reason="unconfirmed previous reservation")
    facts = {"old.Units": previous_debits[0]["units"] if repeat else 0,
             "effects.Count": len(inserted), "effects.Linked": linked,
             "effects.Unchanged": linked and prior == rows and before["debits"] == snapshot["debits"]}
    event = check(name, facts, cause="duplicate-event" if duplicate else "unexpected-outbox-state")
    if extras:
        event["extra_rows"] = extras
    return debit, event


def evaluate(request, first, point, observation, before, snapshot, failure=None):
    item = dict(request, prefix=["A1"] * request["step"], snapshot=snapshot)
    checks = {"scenario": check("scenario", {"req.Key": int(request["key"] == "A"),
                                              "req.Units": request["units"]})}
    if observation is None:
        checks["reply"] = check("reply", reason=failure)
        checks["staged"] = check("staged", reason=failure)
    else:
        item.update(reply=observation["reply"], visits=observation["visits"])
        checks["reply"] = check("reply", {"result.Reserved": item["reply"] == "reserved"})
        visits = item["visits"]
        if point and len(visits) == 1 and visits[0]["line"] == point:
            checks["staged"] = check("staged", {"point.Debits": visits[0]["debits"],
                                                "point.Rows": visits[0]["rows"]})
        else:
            checks["staged"] = check("staged", reason="missing or ambiguous staged checkpoint")
    name = event_rule(before, request)
    if failure:
        item.update(barrier="unknown", reason=failure)
        checks["debit"] = check("debit", reason=failure)
        checks[name] = check(name, reason=failure)
    else:
        item["barrier"] = observation["barrier"]
        checks["debit"], checks[name] = persistence(before, snapshot, first, request)
    return dict(item, checks=checks)


def summarize(steps, changed):
    statuses = {check["status"] for step in steps for check in step["checks"].values()}
    if "violated" in statuses:
        return "violated"
    if changed or "unknown" in statuses:
        return "unknown"
    return "satisfied"


def localization(steps, variant, current):
    planned = int(variant == "duplicate-event")
    first, second = steps
    event = second["checks"].get("INV-1", {})
    extra = dict(id=2, run=first["run"], key="A", tx=second["tx"], call=second["call"],
                 debit_tx=first["tx"])
    exact = (current and event.get("cause") == "duplicate-event"
             and event["id"] == "reserve/v1/INV-1" and event.get("extra_rows") == [extra]
             and second["prefix"] == ["A1", "A1"] and second["step"] == 2
             and all(s["barrier"] == "committed" for s in steps)
             and all(c["status"] == "satisfied" for s in steps for c in s["checks"].values()
                     if c is not event))
    return dict(planned=planned, located=int(planned and exact))
