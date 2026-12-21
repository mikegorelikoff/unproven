"""Read the research table or the saved projection of a contracts expand report."""
from graphlib import TopologicalSorter
import re

from .evidence import fingerprint
from .graph_rules import FIELDS, KEYS, PLAN, STOCK

PREFIX = PLAN["operation"] + "/"
EDGE = {"before", "action", *FIELDS}
# The v1 expansion domain includes reply codes, scales and the admissible commands.
PROFILE_V1 = "eee95723161cd9c8666f5afe2b8fe89ea13ff81c0f3aacca141e0e2f2a6e9583"


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def _pair(value):
    require(isinstance(value, list) and len(value) == 2 and all(type(n) is int for n in value),
            "expected two integer quantities")
    return value


def _edge(row):
    require(isinstance(row, dict) and {"before", "action"} <= row.keys() <= EDGE,
            "missing edge identity or unsupported field")
    _pair(row["before"])
    action = row["action"]
    require(isinstance(action, dict) and set(action) == {"key", "units"}
            and isinstance(action["key"], str) and type(action["units"]) is int, "invalid action")
    if "after" in row:
        _pair(row["after"])
    for name in ("rule", "reply"):
        if name in row:
            require(isinstance(row[name], str), "invalid " + name)
    if "available" in row:
        require(type(row["available"]) is int, "invalid available stock")
    return row


def _state(state):
    require(isinstance(state, dict) and set(state) == {"stock", "accepted"}
            and type(state["stock"]) is int, "invalid expansion state")
    accepted = state["accepted"]
    require(isinstance(accepted, dict) and accepted.keys() <= set(KEYS)
            and all(type(n) is int and n > 0 for n in accepted.values()), "invalid accepted quantities")
    return [accepted.get(key, 0) for key in KEYS]


def _projection(row, inputs):
    require(isinstance(row, dict) and row.get("status") == "valid", "open expansion transition")
    require(row.keys() <= {"before", "action", "matches", "status", "rule", "line", "file",
                           "clause_revision", "requirement", "after", "reply", "delta", "witness",
                           "source_sha256"}, "unsupported expansion field")
    name = row["rule"]
    require(isinstance(name, str) and name.startswith(PREFIX) and row["matches"] == [name]
            and name in inputs["rules"] and row["clause_revision"] == inputs["rules"][name]
            and row["source_sha256"] == inputs["source"], "inconsistent edge binding")
    rule = name[len(PREFIX):]
    requirement = row["requirement"]
    require(isinstance(requirement, dict) and requirement.get("clause") == rule
            and fingerprint(requirement) == inputs["requirements"].get(requirement["id"]), "wrong edge requirement")
    before = _state(row["before"])
    require(row["before"]["stock"] == STOCK - sum(before), "inconsistent pre-state stock")
    edge = dict(before=before, action=row["action"], rule=rule)
    if "after" in row:
        edge.update(after=_state(row["after"]), available=row["after"]["stock"])
    for key, field in (("reply", "reply"), ("delta", "emitted")):
        if key in row:
            edge[field] = row[key]
    return _edge(edge)


def _rows(initial, rows, convert):
    table = dict(revision=1, initial=initial, transitions=[])
    for index, row in enumerate(rows):
        try:
            edge = convert(row)
            if "emitted" in edge and not (isinstance(edge["emitted"], list)
                                          and all(isinstance(k, str) for k in edge["emitted"])):
                # Retain independent response and stock observations.
                table.setdefault("issues", []).append(dict(reason="invalid event delta", row=index))
                edge = {k: v for k, v in edge.items() if k != "emitted"}
            table["transitions"].append(edge)
        except (ValueError, KeyError, TypeError) as error:
            # One unreadable observation cannot justify discarding other observations.
            table.setdefault("issues", []).append(dict(reason=str(error), row=index))
    return table


def _expansion(data):
    require(data.get("method") == "bounded-expansion" and data.get("scope") == "candidate-model"
            and "transitions" not in data and "initial" not in data and "revision" not in data,
            "ambiguous or unsupported graph format")
    profile = data["profile"]
    require(isinstance(profile, dict), "invalid expansion profile")
    if profile["operation"] != PLAN["operation"] or data["status"] == "stale":
        return None, dict(status="stale", reason="expansion version")
    require(_state(profile["initial"]) == PLAN["initial"] and profile["initial"]["stock"] == STOCK
            and profile["events"] == [], "wrong initial state or journal")
    inputs = data["inputs"]
    require(isinstance(inputs, dict) and fingerprint(inputs) == data["fingerprint"]
            and inputs["profile"] == fingerprint(profile) == PROFILE_V1, "wrong expansion profile or inputs")
    require(isinstance(data["table"], list), "incomplete expansion")
    require(isinstance(inputs["rules"], dict) and isinstance(inputs["requirements"], dict)
            and inputs["source"] == data["source_sha256"]
            and all(isinstance(x, str) and re.fullmatch("[0-9a-f]{64}", x) for x in
                    (inputs["implementation"], inputs["source"], inputs["verifier"])), "invalid versions")
    revisions, dependencies = {}, {}
    for rule in data["rules"]:
        binding = {k: rule[k] for k in ("id", "kind", "function", "predicate", "dependencies")}
        if rule["kind"] == "assert":
            binding["point"] = rule["point"]
        name = rule["id"]
        require(isinstance(name, str) and name.startswith(PREFIX) and name not in revisions
                and fingerprint(binding) == rule["revision"], "inconsistent rule revision")
        deps = rule["dependencies"]
        require(isinstance(deps, list) and len(deps) == len(set(deps))
                and set(deps) <= inputs["rules"].keys(), "missing or duplicate dependency")
        dependencies[name] = deps
        revisions[name] = rule["revision"]
    require(revisions == inputs["rules"], "incomplete rule revisions")
    TopologicalSorter(dependencies).prepare()  # Reject cycles even in non-edge rules.
    table = _rows(PLAN["initial"], data["table"], lambda row: _projection(row, inputs))
    if data["status"] != "valid" or not data["issues"] == data["missing_pairs"] == data["pending"] == []:
        table.setdefault("issues", []).append(dict(reason="incomplete expansion"))
    return table, None


def normalize(data):
    if "table" in data or "profile" in data:
        return _expansion(data)
    require(type(data["revision"]) is int, "invalid graph revision")
    if data["revision"] != PLAN["revision"]:
        return None, dict(status="stale", reason="revision", expected=1, actual=data["revision"])
    require(data.keys() <= {"revision", "initial", "transitions"}, "unsupported graph field")
    require(isinstance(data["transitions"], list), "expected transitions array")
    # The original research format has no start field. Never infer it from the first row.
    initial = _pair(data.get("initial", PLAN["initial"]))
    return _rows(initial, data["transitions"], _edge), None
