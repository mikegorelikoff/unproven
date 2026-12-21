"""Recompute the acceptance measurements from ordered adapter transcripts."""
from uuid import uuid4

from . import protocol
from .evidence import fingerprint
from .reserve import assess, environment
from .runtime import check_step
from .samples import RESERVE


def _cases(plan, trusted, build):
    for lang in plan["languages"]:
        yield lang, "control", build[lang], RESERVE.traces
        # The defects belong to the separate fixture, never to the build.
        for variant, control in plan["controls"].items():
            yield lang, variant, trusted[lang], [control["steps"]]


def collect(plan, trusted, build):
    samples = {}
    for lang, variant, source, traces in _cases(plan, trusted, build):
        run = uuid4().hex
        try:
            raw, error = protocol.execute(source, run, variant, traces, environment=environment())
            wire = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            wire = exc.object[:exc.start].decode("utf-8")
            error = error or "invalid UTF-8 observation"
        except (ValueError, OSError) as exc:
            wire, error = "", str(exc)
        samples.setdefault(lang, {})[variant] = dict(run=run, wire=wire, execution_error=error)
    return dict(run=uuid4().hex, samples=samples)


def _judge(sample, source, traces, reference, table):
    packets = {}
    failure = sample["execution_error"]
    if failure is not None and (not isinstance(failure, str) or not failure):
        raise ValueError("invalid execution error")
    raw = sample["wire"].encode("utf-8")
    if len(raw) > protocol.OUTPUT_LIMIT:
        raise ValueError("adapter output limit")
    try:
        for i, j, _, packet in protocol.observations(raw, sample["run"], source.language, traces):
            if (packet.get("points") != {} or
                    not isinstance(packet.get("facts"), dict) or set(packet["facts"]) - RESERVE.fields.keys()):
                raise ValueError(f"incomplete snapshot at {i}:{j}")
            # assess treats the pre-call journal as optional. Here it is required.
            packet.setdefault("events_before", None)
            packets[i, j] = packet
    except (ValueError, RecursionError) as exc:
        failure = failure or f"observation unavailable: {exc}"
    return dict(assess(reference, table, traces, packets, failure), transport_error=failure)


def _clauses(contract, rows):
    """Keep independent table comparison separate from the actual step's promises."""
    rules = contract.order()
    for row in rows:
        packet = row["observation"]
        if packet is None or row["checks"]["before"]["status"] == "unknown":
            continue
        # Use only independently validated fields, including the checked delta.
        values = {k: v for k, v in packet["facts"].items() if type(v) is int}
        observed = {k: v for k, v in row["actual"].items() if k in ("reply", "delta")}
        facts = RESERVE.project(row["action"], row["step"], dict(facts=values, **observed))
        row["clauses"], _ = check_step(contract, rules, facts, packet)


def _records(plan, lang, variant, run, result, contract):
    control = plan["controls"].get(variant)
    _clauses(contract, result["records"])
    scope = dict(operation=plan["operation"], variant=variant,
                 **({"steps": control["steps"]} if control else plan["coverage"]))
    for goal in ([control["id"]] if control else plan["obligations"]):
        rows = [r for r in result["records"] if r["expected"]["rule"] == goal
                or goal == "reserve/v1/other" or (goal == "reserve/v1/initial" and r["step"] == 1)]
        reason = result["transport_error"] or ("no observations" if not rows else None)
        if control and not reason:
            wrong = [(row["step"], field) for row in result["records"]
                     for field, check in row["checks"].items() if check["status"] != "satisfied"]
            if wrong != [(control["step"], "delta" if variant == "duplicate-event" else "reply")]:
                reason = "control did not reproduce exactly one planned discrepancy"
        hits, mismatch = 0, None
        for row in rows:
            status, issue = row.get("clauses", {}).get(goal.rsplit("/", 1)[1], ("unknown", result["reason"]))
            if status in ("inactive", "unknown"):
                reason = reason or issue or "planned case not reached"
                continue
            hits += 1
            if status == "violated" and mismatch is None:
                mismatch = dict(trace=row["trace"], step=row["step"])
        status = "unknown" if reason else "violated" if mismatch else "satisfied"
        record = dict(language=lang, id=goal, variant=variant, run=run, method=plan["method"],
                      scope=scope, status=status, reason=reason, hits=hits, counterexample=mismatch)
        if control:
            record["failure"] = result["first_failure"]
        yield record


def _expected(plan):
    for lang in plan["languages"]:
        for goal in plan["obligations"]:
            yield (lang, "control", goal), dict(status="satisfied")
        for variant, control in plan["controls"].items():
            duplicate = variant == "duplicate-event"
            failure = dict(**control, trace=1, field="delta" if duplicate else "reply",
                           expected=[] if duplicate else "conflict", observed=["A"] if duplicate else "reserved")
            yield (lang, variant, control["id"]), dict(status="violated", failure=failure)


def _unique(run, seen):
    if not isinstance(run, str) or not run or run in seen:
        raise ValueError("missing or repeated run ID")
    seen.add(run)


def _check(actual, wanted, label):
    if not isinstance(actual, dict) or set(actual) != set(wanted):
        raise ValueError(f"incomplete or unexpected {label}")
    for key, value in wanted.items():
        if fingerprint(actual[key]) != fingerprint(value):
            raise ValueError(f"unexpected {label}.{key}")


def _record_index(run, pairs, errors):
    rows = run.get("records")
    index = {}
    for row in rows if isinstance(rows, list) else []:
        key = tuple(row.get(k) for k in ("language", "variant", "id")) if isinstance(row, dict) else ()
        if not all(isinstance(part, str) for part in key) or key not in pairs:
            errors.append("unexpected record")
        else:
            index.setdefault(key, []).append(row)
    return index


def evaluate(plan, trusted, build, reference, table, runs, *, saved, revision):
    """Use plan keys as denominator. Stored summaries and verdicts are claims."""
    pairs = {key: dict(language=key[0], variant=key[1], id=key[2], expected=wanted,
                       outcomes=[], errors=[]) for key, wanted in _expected(plan)}
    errors, seen = [], set()
    if not isinstance(runs, list) or len(runs) != plan["runs"]:
        errors.append("expected two clean runs")
    status = "satisfied"
    for i in range(plan["runs"]):
        run = runs[i] if isinstance(runs, list) and i < len(runs) else None
        label = f"run {i + 1}"
        try:
            if not isinstance(run, dict):
                raise ValueError("missing run")
            if run.get("revision") != revision:
                status = "stale"
                raise ValueError("missing or different build revision")
            _unique(run.get("run"), seen)
            samples = run["samples"]
            if not isinstance(samples, dict) or set(samples) - set(plan["languages"]):
                raise ValueError("unexpected samples")
            if not saved:
                run["records"] = []
            if set(run) - {"run", "samples", "records", "revision"}:
                raise ValueError("unexpected run fields")
        except (KeyError, ValueError) as exc:
            for pair in pairs.values():
                pair["errors"].append(f"{label}: {exc}")
                pair["outcomes"].append(None)
            continue
        index = _record_index(run, pairs, errors)
        for lang, variant, source, traces in _cases(plan, trusted, build):
            targets = [key for key in pairs if key[:2] == (lang, variant)]
            try:
                if not isinstance(samples[lang], dict) or set(samples[lang]) - {"control", *plan["controls"]}:
                    raise ValueError("unexpected variant")
                sample = samples[lang][variant]
                _unique(sample["run"], seen)
                measurement = _judge(sample, source, traces, reference, table)
                summary = {k: v for k, v in measurement.items() if k != "records"}
                summary.update(source=source.digest, reference=reference["fingerprint"], observer=lang,
                               revision=fingerprint([revision, sample["run"]]))
                consistent = True
                if saved:
                    prior = sample.get("summary")
                    if not isinstance(prior, dict):
                        raise ValueError("missing sample summary")
                    if any(prior.get(k) != summary[k] for k in ("revision", "source", "observer", "reference")):
                        status = "stale"
                        raise ValueError("sample summary belongs to different inputs")
                    try:
                        _check(prior, summary, "sample summary")
                    except ValueError as exc:
                        consistent = False
                        errors.append(f"{label} {lang} {variant}: {exc}")
                else:
                    sample["summary"] = summary
                if set(sample) != {"run", "wire", "execution_error", "summary"}:
                    raise ValueError("unexpected sample fields")
            except (KeyError, ValueError, TypeError, AttributeError, RecursionError) as exc:
                for key in targets:
                    pairs[key]["errors"].append(f"{label} {lang} {variant}: invalid sample: {exc}")
                    pairs[key]["outcomes"].append(None)
                continue
            if variant == "control" and summary["status"] != "satisfied":
                errors.append(f"{label} {lang}: {summary['reason'] or 'reference mismatch'}")
                if consistent and status != "stale" and summary["status"] == "violated":
                    status = "violated"
            for record in _records(plan, lang, variant, sample["run"], measurement, trusted[lang].single()):
                key = (lang, variant, record["id"])
                pair = pairs[key]
                if not saved:
                    run["records"].append(record)
                    index[key] = [record]
                records = index.get(key, [])
                actual = records[0] if len(records) == 1 else None
                pair["outcomes"].append(actual)
                try:
                    if actual is None:
                        raise ValueError("missing or duplicate record")
                    if actual.get("status") == "stale":
                        status = "stale"
                    if actual.get("status") in ("unknown", "stale"):
                        raise ValueError(f"{actual['status']}: {actual.get('reason') or 'no current evidence'}")
                    _check(actual, record, "record")
                    for field, expected in pair["expected"].items():
                        if fingerprint(record[field]) != fingerprint(expected):
                            raise ValueError(f"unexpected {field}")
                except ValueError as exc:
                    pair["errors"].append(f"{label} {lang} {variant} {key[2]}: {exc}")
    matched = sum(not pair["errors"] for pair in pairs.values())
    errors.extend(error for pair in pairs.values() for error in pair["errors"])
    if errors and status == "satisfied":
        status = "unknown"
    return dict(status=status, score=dict(matched=matched, total=len(pairs)),
                pairs=list(pairs.values()), errors=errors, reason=next(iter(errors), None))
