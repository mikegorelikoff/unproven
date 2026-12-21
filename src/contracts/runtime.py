"""Assess evidence one call at a time; implication never substitutes for a visit."""
from collections import Counter
from datetime import datetime, timezone
from uuid import uuid4

from . import protocol
from .evidence import fingerprint, identity, runtime_identity
from .samples import select


def trace_id(source, sample, variant, steps):
    return identity(source, corpus=sample.traces, protocol=1, variant=variant, steps=steps,
                    runtime=runtime_identity(source.language))


def check_step(contract, rules, facts, packet):
    visits = packet.get("points", {})
    points = {}
    if not isinstance(visits, dict):
        raise ValueError("invalid point observations")
    for rule in rules:
        if rule.kind == "assert":
            samples = visits.get(str(rule.line), [])
            if type(samples) is not list or any(type(v) is not dict for v in samples):
                raise ValueError("invalid point values")
            points[rule.name] = samples
    if set(visits) - {str(r.line) for r in rules if r.kind == "assert"}:
        raise ValueError("unexpected assertion location")
    # Cross-point names have a value only when a single visit supplies it.
    if len(points) == 1:
        samples = next(iter(points.values()))
        if len(samples) == 1 and "paid.Cents" in samples[0]:
            facts["paid.Cents"] = samples[0]["paid.Cents"]

    def evaluate(expr, values):
        missing = sorted(n for n in expr.names if type(values.get(n)) is not contract.types.name_type(n))
        if missing:
            return None, "missing or mistyped: " + ", ".join(missing)
        return expr.evaluate(values), None

    guards = {r.name: evaluate(r.guard, facts) for r in rules if r.guard}
    matches = [name for name, (hit, _) in guards.items() if hit]
    unavailable = {name: reason for name, (_, reason) in guards.items() if reason}
    case_problem = None
    if unavailable:
        case_problem = "unavailable guard: " + "; ".join(
            f"{name}: {reason}" for name, reason in unavailable.items())
    elif len(matches) > 1:
        case_problem = "overlapping cases: " + ", ".join(matches)
    elif guards and not matches:
        case_problem = "no matching case"
    results = {}
    for rule in rules:
        status, reason = "satisfied", None
        blocked = [dep for dep in rule.deps if results[dep][0] != "satisfied"]
        if rule.guard and case_problem and (guards[rule.name][0] is not False
                                           or not (matches or unavailable)):
            status, reason = "unknown", case_problem
        elif rule.guard and not guards[rule.name][0]:
            status = "inactive"
        elif blocked:
            status, reason = "unknown", "open dependencies: " + ", ".join(blocked)
        elif rule.kind == "assert" and not points[rule.name]:
            status, reason = "unknown", "assertion not visited"
        else:
            samples = points[rule.name] if rule.kind == "assert" else [facts]
            for sample in samples:
                result, reason = evaluate(rule.expr, sample)
                if result is None:
                    status = "unknown"
                    break
                if not result:
                    status, reason = "violated", "predicate false"
                    break
        results[rule.name] = status, reason
    return results, (list(unavailable) or matches) if case_problem else None


def verify(source, variant="control", previous=None):
    sample = select(source)
    contract = source.single()
    rules = contract.order()
    traces = sample.traces
    replay = previous is not None
    if replay:
        try:
            trace = previous["reproducer"]
            steps, saved_variant = trace["steps"], trace["variant"]
            saved_id = trace["fingerprint"]
        except (KeyError, TypeError) as error:
            raise ValueError("invalid reproducer") from error
        if saved_id != trace_id(source, sample, saved_variant, steps):
            return dict(status="stale", method="replay", scope="samples",
                        reason="source, verifier, runtime, corpus or inputs changed", sha256=source.digest)
        if saved_variant not in sample.variants or type(steps) is not list or not steps or not any(
                fingerprint(steps) == fingerprint(t[:len(steps)]) for t in traces):
            raise ValueError("invalid replay inputs")
        variant = saved_variant if variant is None else variant
        traces = [steps]
    if variant not in sample.variants:
        raise ValueError("expected variant: " + ", ".join(sample.variants))

    run = uuid4().hex
    report = dict(run=run, timestamp=datetime.now(timezone.utc).isoformat(),
                  method="replay" if replay else "bounded-samples", scope="samples",
                  observer=source.language, file=str(source.path), sha256=source.digest,
                  variant=variant, traces=len(traces), steps=sum(map(len, traces)),
                  assumptions=["trusted local adapter", "synchronous completion"])
    if replay:
        report["previous_run"] = previous.get("run")
    counts = {r.name: Counter() for r in rules}
    reasons = {r.name: Counter() for r in rules}
    failed, unknown = set(), set()
    shortest = {}
    records = []
    observed = 0
    missing_journal = 0
    failure = None
    prior = None
    previous_key = None
    try:
        raw, failure = protocol.execute(source, run, variant, traces)
        for trace, step, action, packet in protocol.observations(raw, run, source.language, traces):
            facts = {}
            projection_error = None
            try:
                facts = sample.project(action, step, packet)
                if step > 1:
                    if prior is None:
                        raise ValueError("previous observation unavailable")
                    sample.check_continuity(prior, facts, previous_key != action["key"])
                results, case_targets = check_step(contract, rules, facts, packet)
                prior, previous_key = facts, action["key"]
            except ValueError as error:
                projection_error = str(error)
                case_targets = None
                prior = None
                results = {r.name: ("unknown", projection_error) for r in rules}
            observed += 1
            if packet.get("delta") is None:
                # The sample plan requires a journal even if an edited clause
                # no longer references it. A missing delta is never zero.
                unknown.add(trace)
                missing_journal += 1
            if len(traces) == 1:
                records.append(dict(packet, facts=facts,
                                    rules={name: row[0] for name, row in results.items()},
                                    reasons={name: row[1] for name, row in results.items() if row[1]}))
            for rule in rules:
                status, reason = results[rule.name]
                if status == "inactive":
                    continue
                counts[rule.name][status] += 1
                if status == "satisfied":
                    continue
                reasons[rule.name][reason] += 1
                (failed if status == "violated" else unknown).add(trace)
                if rule.guard and case_targets and rule.name not in case_targets:
                    continue
                if status not in shortest or step < shortest[status]["step"]:
                    location = contract.describe(rule)
                    if projection_error or (rule.guard and case_targets == []):
                        location = dict(file=contract.file, function=contract.function,
                                        id=contract.id, line=contract.line)
                    shortest[status] = dict(location, trace=trace, step=step,
                                            status=status, reason=reason, facts=facts,
                                            observation=packet, steps=traces[trace - 1][:step])
    except (OSError, ValueError, RecursionError) as error:
        failure = failure or f"observation unavailable: {error}"

    summaries = []
    for rule in rules:
        count = counts[rule.name]
        if count["violated"]:
            status = "violated"
        elif replay and rule.guard and not count and not failure:
            status = "outside-prefix"
        elif count["unknown"] or failure or not count:
            status = "unknown"
        else:
            status = "satisfied"
        reason = next(iter(reasons[rule.name]), failure or ("no matching samples" if not count else None))
        summaries.append(dict(contract.describe(rule), status=status, hits=count.total(),
                              counts=dict(count), reason=reason, reasons=dict(reasons[rule.name])))
    first = shortest.get("violated") or shortest.get("unknown")
    if failure or missing_journal:
        status = "unknown"
    elif failed:
        status = "violated"
    elif any(r["status"] == "unknown" for r in summaries):
        status = "unknown"
    else:
        status = "satisfied"
    prefix = first["steps"] if first else traces[0]
    reason = failure or (f"missing journal on {missing_journal} calls" if missing_journal else None)
    if status == "unknown" and not reason:
        reason = first["reason"] if first else "no matching samples for at least one rule"
    report.update(status=status, reason=reason, observed_steps=observed, rules=summaries,
                  failed_traces=len(failed), unknown_traces=len(unknown), first_failure=first,
                  reproducer=dict(steps=prefix, variant=variant,
                                  fingerprint=trace_id(source, sample, variant, prefix)))
    if records:
        report["observations"] = records
    return report
