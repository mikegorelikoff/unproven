"""Bounded review of the reserve/v1 specification, without running a program."""
from collections import Counter
from hashlib import sha256
from itertools import product
import re

import z3

from .evidence import fingerprint, identity
from .protocol import decode
from .samples import ACTIONS, RESERVE, select
from .source import ID


METHOD = "bounded-expansion"
ACTIONS_BY_NAME = {a["key"] + str(a["units"]): a for a in ACTIONS}
REPLIES = {value: name for name, value in RESERVE.reply_codes.items()}
KEYS = {"A": 1, "B": 2, "C": 3}
INITIAL = {"stock": 3, "accepted": {}}
PROFILE = dict(operation=RESERVE.operation, initial=INITIAL, events=[], actions=ACTIONS,
               lengths=[1, 2, 3], key_codes=KEYS, reply_codes=RESERVE.reply_codes,
               accepted_units=[0, 1, 2], inventory=3, max_delta=64)
OUTPUTS = {"new.Stock": int, "new.Units": int, "new.Other": int,
           "result.Reply": int, "effects.Count": int, "effects.SameKey": bool}


def _text(value):
    return isinstance(value, str) and bool(value.strip().encode("utf-8"))


def _requirements(raw, cases, operation=RESERVE.operation):
    data = decode(raw)
    if (set(data) != {"operation", "story", "requirements"} or
            data["operation"] != operation or not _text(data["story"]) or
            not isinstance(data["requirements"], list) or not data["requirements"]):
        raise ValueError(f"expected {operation} story and nonempty requirements list")
    items, bindings, pending = {}, {}, []
    for item in data["requirements"]:
        if not isinstance(item, dict):
            raise ValueError("expected a requirement object")
        name, clause = item.get("id"), item.get("clause")
        if (set(item) - {"id", "clause", "text", "revision", "owner"} or
                not _text(name) or not re.fullmatch(ID, name) or
                not _text(item.get("text")) or not _text(item.get("owner")) or
                type(item.get("revision")) is not int or item["revision"] < 1 or
                clause is not None and (not _text(clause) or not re.fullmatch(ID, clause))):
            raise ValueError(f"invalid requirement {name!r}")
        if name in items or clause is not None and clause in bindings:
            raise ValueError(f"duplicate requirement or clause binding for {name}")
        entry = dict(item, story=data["story"], text_sha256=sha256(item["text"].encode()).hexdigest())
        items[name] = entry
        if clause is not None:
            bindings[clause] = entry
        if clause not in cases:
            pending.append(dict(entry, status="pending", reason="no executable case"))
    return items, bindings, pending


def _solve(inputs, rules, key):
    """Solve the active relation, then exclude *all* different output tuples.

    Checking uniqueness before validating bounds prevents a range constraint
    (or a default value from a solver model) from supplying a missing update.
    """
    values = {n: z3.BoolVal(v) if type(v) is bool else z3.IntVal(v) for n, v in inputs.items()}
    outputs = {n: z3.Bool(n) if t is bool else z3.Int(n) for n, t in OUTPUTS.items()}
    if "old.Rejected" in inputs:
        outputs["new.Rejected"] = z3.Int("new.Rejected")
    values.update(outputs)
    solver = z3.Solver()
    solver.set(timeout=1000)
    # SameKey is all(event == key for event in delta), true for an empty list.
    solver.add(z3.Implies(outputs["effects.Count"] == 0, outputs["effects.SameKey"]))
    solver.add(*(rule.expr.evaluate(values, symbolic=True) for rule in rules))
    result = solver.check()
    if result == z3.unknown:
        raise ValueError("solver: " + solver.reason_unknown())
    if result == z3.unsat:
        raise ValueError("inconsistent update")
    model = solver.model()
    solution = {n: model.eval(v, model_completion=True) for n, v in outputs.items()}
    solver.add(z3.Or(*(v != solution[n] for n, v in outputs.items())))
    result = solver.check()
    if result == z3.unknown:
        raise ValueError("uniqueness: " + solver.reason_unknown())
    if result == z3.sat:
        raise ValueError("underdetermined update")

    reply = REPLIES.get(solution["result.Reply"].as_long())
    count = solution["effects.Count"].as_long()
    stock, units, other = (solution["new." + name].as_long() for name in ("Stock", "Units", "Other"))
    if reply is None:
        raise ValueError("unknown reply code")
    if not 0 <= count <= PROFILE["max_delta"] or not z3.is_true(solution["effects.SameKey"]):
        raise ValueError("unsupported event delta")
    if (stock < 0 or units not in PROFILE["accepted_units"] or other not in PROFILE["accepted_units"]
            or stock + units + other != PROFILE["inventory"]):
        raise ValueError("post-state outside reserve/v1 inventory" if "old.Rejected" not in inputs
                         else "post-state outside reserve/v2 inventory")
    amounts = {key: units, "B" if key == "A" else "A": other}
    after = dict(stock=stock, accepted={k: v for k, v in amounts.items() if v})
    if "new.Rejected" in solution:
        # The change experiment only sends requests for A. A rejected request
        # binds that key without consuming stock or becoming a reservation.
        rejected = solution["new.Rejected"].as_long()
        if key != "A" or rejected not in (0, 1, 2, 4) or (units and rejected):
            raise ValueError("unsupported rejected-key state")
        after["rejected"] = {key: rejected} if rejected else {}
    return dict(after=after, reply=reply, delta=[key] * count)


def _transition(contract, rules, bindings, descriptions, before, action, first):
    key = action["key"]
    accepted = before["accepted"]
    inputs = {**KEYS, "req.Key": KEYS[key], "req.Units": action["units"],
              "old.Stock": before["stock"], "old.Units": accepted.get(key, 0),
              "old.Other": accepted.get("B" if key == "A" else "A", 0)}
    output_types = OUTPUTS
    if contract.id == "reserve/v2":
        inputs["old.Rejected"] = before["rejected"].get(key, 0)
        output_types = dict(OUTPUTS, **{"new.Rejected": int})
    input_types = {n: type(v) for n, v in inputs.items()}
    row = dict(before=before, action=action, matches=[], status="unknown")

    def check_fields(rule, expr, types):
        missing = sorted(n for n in expr.names if types.get(n) is not contract.types.name_type(n))
        if missing:
            raise ValueError(f"{rule.name}: unavailable or mistyped: {', '.join(missing)}")

    try:
        for rule in rules:
            if rule.kind == "requires":
                check_fields(rule, rule.expr, dict(input_types, first=bool))
                if not rule.expr.evaluate(dict(inputs, first=first)):
                    raise ValueError(f"{rule.name}: precondition false")
        unavailable = {}
        for rule in rules:
            if rule.guard:
                try:
                    check_fields(rule, rule.guard, input_types)
                except ValueError as error:
                    unavailable[descriptions[rule.name]["id"]] = str(error)
                    continue
                if rule.guard.evaluate(inputs):
                    row["matches"].append(descriptions[rule.name]["id"])
        if unavailable:
            row["unavailable_guards"] = unavailable
            raise ValueError(", ".join(unavailable.values()))
        if not row["matches"]:
            raise ValueError("no matching case")
        if len(row["matches"]) > 1:
            raise ValueError("overlapping cases")
        name = row["matches"][0].rsplit("/", 1)[1]
        clause = descriptions[name]
        row.update(rule=clause["id"], line=clause["line"], file=clause["file"],
                   clause_revision=clause["revision"], requirement=bindings.get(name))
        if not row["requirement"]:
            raise ValueError("case has no requirement")
        active = [r for r in rules if r.kind in ("requires", "ensures") or r.name == name]
        active_names = {r.name for r in active}
        for rule in active:
            blocked = set(rule.deps) - active_names
            if blocked:
                raise ValueError(f"{rule.name}: open dependencies: {sorted(blocked)}")
            if rule.kind != "requires":
                check_fields(rule, rule.expr, input_types | output_types)
        updates = [r for r in active if r.kind != "requires"]
        row.update(_solve(inputs, updates, key), status="valid")
    except ValueError as error:
        row["reason"] = str(error)
    return row


def _enumerate(contract, rules, bindings, descriptions, requested, digest):
    # RESERVE.traces is ordered by length, then ACTIONS order. The first visit
    # to a state/action pair therefore supplies its shortest witness.
    table, cache, hits = {}, {}, Counter()
    explored = completed = 0
    trace = []
    selected = [ACTIONS_BY_NAME[name] for name in requested]
    for steps in RESERVE.traces:
        state, prefix, events = INITIAL, [], []
        for action in steps:
            name = action["key"] + str(action["units"])
            prefix.append(name)
            accepted = state["accepted"]
            pair = (state["stock"], accepted.get("A", 0), accepted.get("B", 0), name)
            first = len(prefix) == 1
            if (pair, first) not in cache:
                item = _transition(contract, rules, bindings, descriptions, state, action, first)
                cache[pair, first] = dict(item, witness=list(prefix), source_sha256=digest)
            row = cache[pair, first]
            explored += 1
            hits.update(row["matches"])
            # A precondition may hold on the first step but fail on a
            # later visit. Keep the first failure, never a later success.
            if pair not in table or table[pair]["status"] == "valid" and row["status"] != "valid":
                table[pair] = row
            if row["status"] == "valid":
                state = row["after"]
                events.extend(row["delta"])
            if steps == selected:
                record = dict(row, step=len(prefix), witness=list(prefix))
                if "after" in row:
                    record["events"] = list(events)
                trace.append(record)
            if row["status"] != "valid":
                break
        else:
            completed += 1
    rows = list(table.values())
    # Keep both first-step and later failures even when the table merges
    # their state/action pair. The cache keeps the shortest prefix of each.
    issues = [row for row in cache.values() if row["status"] == "unknown"]
    missing = []
    for a, b in product(PROFILE["accepted_units"], repeat=2):
        stock = PROFILE["inventory"] - a - b
        if stock < 0:
            continue
        before = dict(stock=stock, accepted={k: v for k, v in (("A", a), ("B", b)) if v})
        for name, action in ACTIONS_BY_NAME.items():
            if (stock, a, b, name) not in table:
                missing.append(dict(before=before, action=action))
    counts = dict(states=len({pair[:3] for pair in table}), pairs=len(rows),
                  steps=sum(map(len, RESERVE.traces)), traces=len(RESERVE.traces),
                  explored_steps=explored, completed_traces=completed)
    return rows, hits, counts, trace, issues, missing


def rule_delta(old, new, descriptions=()):
    """Distinguish a changed binding from an incomparable legacy point digest."""
    a, b = old["rules"], new["rules"]
    changed = {k for k in a.keys() | b.keys() if a.get(k) != b.get(k)}
    if old["source"] == new["source"] and old["verifier"] != new["verifier"]:
        return dict(changed_rules=[]), set()
    # Legacy hashes cover both the predicate and a token offset. The old
    # source is unavailable, so we cannot recover its position within the AST.
    uncertain = (changed.intersection(a, new.get("checkpoint_slots", []))
                 if "checkpoint_slots" not in old else set())
    # Old expand reports can prove that a digest belonged to a header rule.
    # Do not rely on an unverified kind supplied alongside the saved inputs.
    if uncertain and isinstance(descriptions, list):
        for row in descriptions:
            if not isinstance(row, dict) or row.get("kind") not in ("requires", "ensures", "case"):
                continue
            fields = ("id", "kind", "function", "predicate", "dependencies")
            key = row.get("id")
            if (isinstance(key, str) and key in uncertain and all(k in row for k in fields)
                    and fingerprint({k: row[k] for k in fields}) == a[key]):
                uncertain.remove(key)
    result = dict(changed_rules=sorted(changed - uncertain))
    if uncertain:
        result["rule_comparison"] = dict(status="unknown", rules=sorted(uncertain),
                                         reason="legacy checkpoint positions cannot be compared")
    return result, changed


def _previous(path, inputs, current, contract):
    previous = decode(path.read_bytes())
    method, saved = previous.get("method"), previous.get("fingerprint")
    if not isinstance(saved, str) or not re.fullmatch("[0-9a-f]{64}", saved):
        raise ValueError("invalid previous fingerprint")
    comparison = dict(method=method, fingerprint=saved,
                      status="unchanged" if saved == current else "stale")
    if method == "owner-decision":
        if (set(previous) != {"method", "fingerprint", "owner", "decision"}
                or not _text(previous["owner"]) or previous["decision"] not in ("approved", "rejected")):
            raise ValueError("invalid owner decision")
        return comparison
    old = previous.get("inputs")
    if (method != METHOD or not isinstance(old, dict)
            or set(old) not in (set(inputs), set(inputs) - {"checkpoint_slots"})
            or fingerprint(old) != saved or not isinstance(old["rules"], dict)
            or not isinstance(old["requirements"], dict)):
        raise ValueError("invalid previous expansion")
    before, after = old["requirements"], inputs["requirements"]
    comparison["changed_requirements"] = sorted(
        n for n in before.keys() | after.keys() if before.get(n) != after.get(n))
    delta, affected = rule_delta(old, inputs, previous.get("rules"))
    comparison.update(delta)
    comparison["implementation_changed"] = old["implementation"] != inputs["implementation"]
    changed = {name.rsplit("/", 1)[-1] for name in affected}
    comparison["dependents"] = sorted(f"{contract.id}/{name}" for name in contract.rules.keys() - changed
                                      if contract.ancestors(name) & changed)
    return comparison


def source_revisions(source):
    """Keep local annotation changes separate from implementation changes."""
    contract = source.single()
    descriptions = {}
    for rule in contract.order():
        data = contract.describe(rule)
        binding = {k: data[k] for k in ("id", "kind", "function", "predicate", "dependencies")}
        if "scope" in data:
            binding["scope"] = data["scope"]
        if rule.kind == "assert":
            binding["point"] = rule.point
        data["revision"] = fingerprint(binding)
        descriptions[rule.name] = data
    return descriptions, dict(rules={r["id"]: r["revision"] for r in descriptions.values()},
                              checkpoint_slots=sorted(r["id"] for r in descriptions.values() if "point" in r or "scope" in r),
                              implementation=fingerprint([(t, n, v.hex() if v else None)
                                                          for t, n, v in source.code_tokens()]),
                              source=source.digest)


def expand(source, requirements, trace=None, previous=None, *, requirements_data=None):
    if select(source) is not RESERVE:
        raise ValueError("expand requires reserve/v1 in Python or TypeScript")
    requested = [] if trace is None else trace.split(",")
    if len(requested) > 3 or any(s not in ACTIONS_BY_NAME for s in requested):
        raise ValueError("expected one to three reserve actions, e.g. A4,A1")
    contract = source.single()
    rules = contract.order()
    cases = {r.name for r in rules if r.guard}
    if requirements_data is None:
        requirements_data = requirements.read_bytes()
    items, bindings, pending = _requirements(requirements_data, cases)
    descriptions, revisions = source_revisions(source)
    inputs = dict(**revisions, requirements={name: fingerprint(item) for name, item in items.items()},
                  profile=fingerprint(PROFILE),
                  verifier=identity(source, method=METHOD, corpus=RESERVE.traces))
    current = fingerprint(inputs)
    prior = _previous(previous, inputs, current, contract) if previous is not None else None
    rows, hits, counts, steps, issues, missing = _enumerate(
        contract, rules, bindings, descriptions, requested, source.digest)
    unavailable = {name: reason for row in issues
                   for name, reason in row.get("unavailable_guards", {}).items()}
    zero_hits = ("no observed match during incomplete exploration" if issues or missing
                 else "no matching inputs")
    for rule in rules:
        data = descriptions[rule.name]
        if rule.guard:
            data.update(hits=hits[data["id"]], requirement=bindings.get(rule.name))
            if not data["hits"]:
                data.update(status="unknown", reason=unavailable.get(data["id"], zero_hits),
                            domain=dict(PROFILE, **counts))
            elif not data["requirement"]:
                data.update(status="unknown", reason="case has no requirement")
        if rule.kind == "assert":
            data.update(status="unknown", reason="no program execution")
    open_rules = [d for d in descriptions.values() if d.get("status") == "unknown"]
    status = "unknown" if issues or missing or open_rules or pending else "valid"
    coverage = [{"reason": f"missing {len(missing)} expected state/action pairs"}] if missing else []
    reason = (issues or coverage or open_rules or pending or [{}])[0].get("reason")
    report = dict(status=status, reason=reason, method=METHOD, scope="candidate-model",
                  profile=PROFILE, local=True, executed=False, code_checked=False, ci_eligible=False,
                  owner_decision=dict(status="pending", fingerprint=current),
                  source_sha256=source.digest, file=str(source.path), function=contract.function,
                  language=source.language, requirements_file=str(requirements),
                  inputs=inputs, fingerprint=current, rules=list(descriptions.values()),
                  pending=pending, table=rows, issues=issues, missing_pairs=missing, **counts)
    if requested:
        report.update(requested_trace=requested, trace=steps)
    if prior:
        report.update(previous=prior, current_status=status)
        if prior["status"] == "stale":
            report.update(status="stale", reason="previous review refers to different inputs")
    return report
