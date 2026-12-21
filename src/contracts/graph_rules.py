"""Independent reserve/v1 oracle. No source interpreter, application or generator."""
from collections import Counter, deque

from .graph_assumptions import FIELDS as GOAL_FIELDS, observe

KEYS = ("A", "B")
STOCK = 3
START = (0, 0)
ACTIONS = tuple((key, units) for key in KEYS for units in (1, 2, 4))
FIELDS = ("rule", "reply", "after", "available", "emitted")
PLAN = dict(operation="reserve/v1", revision=1, initial=list(START), stock=STOCK,
            actions=[dict(key=k, units=n) for k, n in ACTIONS], events=[],
            assumptions=["state is exactly the accepted quantities for A and B",
                         "free stock equals three minus both quantities",
                         "one synchronous action, ordered event delta, no hidden state"])


def _destination(before, key, units):
    after = list(before)
    position = KEYS.index(key)
    if not before[position] and units <= STOCK - sum(before):
        after[position] = units
    return tuple(after)


def transition(before, key, units):
    position = KEYS.index(key)
    occupied = before[position]
    after = list(_destination(before, key, units))
    emitted = []
    if occupied:
        if occupied == units:
            rule, reply = "INV-1", "reserved"
        else:
            rule, reply = "REQ-2", "conflict"
    elif units > STOCK - sum(before):
        rule, reply = "REQ-3", "insufficient"
    else:
        rule, reply = "REQ-1", "reserved"
        emitted.append(key)
    return dict(rule=rule, reply=reply, after=after, available=STOCK - sum(after), emitted=emitted)


def _reachable(confirmed=None):
    # The full oracle defines coverage. For witnesses only, follow confirmed prefixes.
    queue = deque([START])
    paths = {START: []}
    edges = {}
    while queue:
        before = queue.popleft()
        for key, units in ACTIONS:
            path = paths[before] + [key + str(units)]
            index = before, key, units
            edges[index] = path
            if confirmed is not None and index not in confirmed:
                continue
            destination = _destination(before, key, units)
            if destination not in paths:
                paths[destination] = path
                queue.append(destination)
    return paths, edges


def unknown(reason, **details):
    return dict(status="unknown", reason=reason, **details)


def _differences(row, trace, expected):
    return [dict(status="violated", obligation=expected["rule"], trace=trace, field=name,
                 expected=expected[name], actual=row[name])
            for name in FIELDS if name in row and row[name] != expected[name]]


def check(table):
    """Check coverage before awarding a semantic verdict. Keep independent failures."""
    if table["revision"] != PLAN["revision"]:
        return dict(status="stale", reason="revision", expected=PLAN["revision"], actual=table["revision"])
    if table["initial"] != PLAN["initial"]:
        return unknown("wrong initial state", expected=PLAN["initial"].copy(), actual=table["initial"])
    paths, edges = _reachable()
    limit = table.get("limit", len(edges))
    domain = list(edges)
    checked = set()
    measurements = {name: dict(checked=0, matched=0) for name in GOAL_FIELDS}
    records = {}
    gaps = [unknown(**issue) for issue in table.get("issues", [])]
    if limit < len(domain):
        gaps.insert(0, unknown("transition budget exhausted", trace=edges[domain[limit]]))
    for row in table["transitions"]:
        action = row["action"]
        index = (tuple(row["before"]), action["key"], action["units"])
        if index not in edges:
            gaps.append(unknown("extra edge", before=row["before"], action=action))
        elif index in records:
            gaps.append(unknown("duplicate edge", trace=edges[index]))
            records[index] = None
        else:
            records[index] = row
    violations = {}
    hits = Counter()
    confirmed = set()
    for index in domain[:limit]:
        trace = edges[index]
        if index not in records:
            gaps.append(unknown("missing edge", trace=trace))
            continue
        row = records[index]
        if row is None:
            continue
        if "after" in row and tuple(row["after"]) not in paths:
            gaps.append(unknown("destination outside graph", trace=trace, actual=row["after"]))
            continue
        expected = transition(*index)
        observe(measurements, row, expected)
        differences = _differences(row, trace, expected)
        if differences:
            violations[index] = differences
        missing = [name for name in FIELDS if name not in row]
        if missing:
            gaps.extend(unknown("missing field", trace=trace, field=name) for name in missing)
            continue
        checked.add(index)
        if not differences:
            confirmed.add(index)
            hits[expected["rule"]] += 1
    failures = []
    if violations:
        _, reachable = _reachable(confirmed)
        failures = [dict(failure, trace=path) for index, path in reachable.items()
                    for failure in violations.get(index, ())]
    remaining = [dict(before=list(state), action=dict(key=key, units=units), trace=trace)
                 for (state, key, units), trace in edges.items() if (state, key, units) not in checked]
    budget = dict(limit=limit, checked=len(checked), total=len(edges), unchecked=remaining)
    coverage = dict(states=len(paths), transitions=len(edges), matched=sum(hits.values()),
                    per_rule=dict(hits))
    details = dict(coverage=coverage, budget=budget, measurements=measurements, counterexamples=failures)
    if gaps:
        return dict(gaps[0], **details, gaps=gaps)
    if failures:
        return dict(failures[0], **details)
    return dict(status="satisfied", **details)
