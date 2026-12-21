"""Trusted reserve/v1 obligations. A submitted manifest is data, never the evaluator."""
from .evidence import fingerprint

# Dependency order is topological. Only these edges can justify a conclusion.
PREMISES = {
    "state": "accepted quantities A and B, stock 3 minus their sum",
    "observer": "ordered transition deltas",
    "journal": "all partitions",
}
DEPENDENCIES = {
    "reply": ["state"],
    "stock": ["state"],
    "event-count": ["state", "observer", "journal"],
    "event-keys": ["state", "observer", "journal"],
    "whole-journal": ["event-count", "event-keys"],
    "reserve": ["reply", "stock", "whole-journal"],
}
PROTECTED = dict(premises=PREMISES, goals=DEPENDENCIES)
FIELDS = {
    "reply": ["rule", "reply"],
    "stock": ["after", "available"],
    "event-count": ["emitted"],
    "event-keys": ["emitted"],
}


def observe(counters, row, expected):
    """Count each field check independently, including simultaneous discrepancies."""
    for name, fields in FIELDS.items():
        if not all(k in row for k in fields):
            continue
        counts = counters[name]
        counts["checked"] += 1
        if name == "event-count":
            equal = len(row["emitted"]) == len(expected["emitted"])
        elif name == "event-keys":
            equal = row["emitted"] == expected["emitted"]
        else:
            equal = all(row[k] == expected[k] for k in fields)
        counts["matched"] += int(equal)


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _links(manifest):
    return _mapping(manifest.get("goals"))


def _matches(links, expected):
    return (isinstance(links, list) and all(isinstance(dep, str) for dep in links)
            and sorted(links) == sorted(expected))


def _complete(manifest):
    links = _links(manifest)
    return (links.keys() == DEPENDENCIES.keys()
            and all(_matches(links[k], v) for k, v in DEPENDENCIES.items()))


def _problems(manifest):
    """Compare sets and content, never traverse candidate links, even on cycles."""
    premises, links = _mapping(manifest.get("premises")), _links(manifest)
    errors = {}
    if manifest.keys() != PROTECTED.keys() or premises.keys() - PREMISES.keys() or links.keys() - DEPENDENCIES.keys():
        errors["reserve"] = "unexpected or missing manifest entries"
    for name, expected in PREMISES.items():
        if premises.get(name) != expected:
            errors[name] = ("stub observer" if name == "observer" and premises.get(name) == "stub"
                            else "missing or unconfirmed premise")
    for name, parents in DEPENDENCIES.items():
        if name not in links:
            errors[name] = "missing goal"
        elif not _matches(links[name], parents):
            errors[name] = "dependencies differ from protected plan"
    return errors


def _paths(roots):
    paths = {name: [[name]] if name in roots else [] for name in PREMISES}
    for name, parents in DEPENDENCIES.items():
        paths[name] = [[name]] if name in roots else []
        for parent in parents:
            paths[name].extend([*path, name] for path in paths[parent])
    return paths


def _supported(failure, paths):
    for name, fields in FIELDS.items():
        if paths[name] or failure["field"] not in fields:
            continue
        if name != "event-count" or len(failure["expected"]) != len(failure["actual"]):
            return True
    return False


def assess(report, manifest):
    """Keep local observations distinct from claims conditioned on the protected plan."""
    errors = _problems(manifest)
    paths = _paths(errors)
    measurements = report.pop("measurements")
    goals = {}
    for name, parents in DEPENDENCIES.items():
        goal = dict(depends_on=parents.copy())
        goals[name] = goal
        if name in measurements:
            goal.update(measurements[name], fields=FIELDS[name].copy())
        if paths[name]:
            goal.update(status="unknown", blocked_by=paths[name], reason=errors[paths[name][0][0]])
        elif name in measurements:
            if goal["checked"] < report["budget"]["total"]:
                goal.update(status="unknown", reason="unchecked observations")
            else:
                goal["status"] = "satisfied" if goal["checked"] == goal["matched"] else "violated"
        else:
            statuses = {goals[parent]["status"] for parent in parents}
            if "unknown" in statuses:
                goal.update(status="unknown", reason="unfinished dependency")
            else:
                goal["status"] = "violated" if "violated" in statuses else "satisfied"
    # Completeness of the table is also required, independently of individual fields.
    if report["status"] == "unknown":
        goals["reserve"].update(status="unknown", reason=report["reason"])
    if errors:
        report["counterexamples"] = [f for f in report["counterexamples"] if _supported(f, paths)]
        if report["status"] == "violated":
            for key in ("obligation", "trace", "field", "expected", "actual"):
                del report[key]
        report.update(status="unknown", reason="unresolved graph assumptions")
    report.update(goals=goals, issues=errors,
                  replay_scope="dependent goals" if _complete(manifest) else "reserve/v1")


def whole_replay():
    return dict(stale_goals=list(DEPENDENCIES), replay_scope="reserve/v1")


def invalidation(saved, report, changed):
    """A missing map has no safe narrower replay scope. Use only protected links."""
    old, new = saved.get("assumptions"), report.get("assumptions")
    if (changed != ["assumptions"] or not isinstance(old, dict) or not isinstance(new, dict)
            or fingerprint(old) != saved["inputs"].get("assumptions")
            or not _complete(old) or not _complete(new)):
        return whole_replay()
    before, after = _mapping(old.get("premises")), _mapping(new.get("premises"))
    roots = sorted(k for k in PREMISES if (k in before) != (k in after) or
                   fingerprint(before.get(k)) != fingerprint(after.get(k)))
    if not roots or set(before) != set(after) or old.keys() != new.keys():
        return whole_replay()
    paths = _paths(roots)
    return dict(changed_premises=roots, stale_goals=[g for g in DEPENDENCIES if paths[g]],
                replay_scope="dependent goals")
