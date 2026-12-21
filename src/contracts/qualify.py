"""Two clean executions of the reserve corpus, scored against fixed controls."""
from hashlib import sha256
from uuid import uuid4

from . import checkpoints, profile, qualification_checks as extra
from .runners import GROUPS, adapters
from .compare import SEEDS, _program, program_changes
from .evidence import fingerprint
from .expand import ACTIONS_BY_NAME, expand, rule_delta
from .protocol import decode, validate_packet
from .reserve import _events, environment, expectations, run_sample, trace_key
from .samples import RESERVE
from .source import parse_source

METHOD = "reserve-qualification"
MISSING = "missing-journal"
DUPLICATE = "duplicate-event"
CASES = {
    # Variant, exact trace, expected outcome. No saved result sets the denominator.
    "success": ("control", ("A1",), "satisfied"),
    "domain-error": ("control", ("A1", "A2"), "satisfied"),
    "replay": ("control", ("A1", "A1"), "satisfied"),
    "effect": (DUPLICATE, ("A1", "A1"), "violated"),
    "missing-observation": (MISSING, ("A1",), "unknown"),
}
FAILURES = {"control": 0, DUPLICATE: 62, "ignore-conflict": 116, MISSING: 0}
NO_JOURNAL = "missing or invalid journal"


def _trace(names):
    actions = [ACTIONS_BY_NAME[name] for name in names]
    return RESERVE.traces.index(actions) + 1, actions


def _record(result, case, names):
    trace, _ = _trace(names)
    steps = [r for r in result["records"] if r["trace"] == trace]
    checks = [check for step in steps for check in step["checks"].values()]
    reason = next((c["reason"] for c in checks if c["status"] == "unknown"), None)
    failed = any(c["status"] == "violated" for c in checks)
    return dict(language=result["observer"], case=case, run=result["run"],
                method="bounded-samples", scope=dict(operation=RESERVE.operation,
                                                     variant=result["variant"], trace=trace),
                status="unknown" if reason else "violated" if failed else "satisfied",
                reason=reason, steps=steps)


def _corpus_issue(result):
    """Counts alone cannot distinguish different defects on the same traces."""
    variant = result["variant"]
    journal = []
    for step in result["records"]:
        if step["step"] == 1:
            journal = []
        packet = step["observation"]
        if packet is None:
            return result["reason"] or "missing observation"
        expected = step["expected"]
        if expected.get("reason"):
            return expected["reason"]
        call = packet["call"]
        wanted = {k: expected[k] for k in ("before", "after", "reply")}
        if variant == "ignore-conflict" and expected["rule"] == SEEDS[variant]["id"]:
            wanted["reply"] = "reserved"
        if variant == MISSING:
            if (step["checks"]["delta"]["status"] != "unknown"
                    or {"events", "delta", "events_before"}.intersection(packet)):
                return f"unexpected missing-journal observation at {call}"
        else:
            if packet.get("events_before") != journal:
                return f"unexpected journal snapshot at {call}"
            duplicate = variant == DUPLICATE and expected["rule"] == SEEDS[variant]["id"]
            wanted["delta"] = [step["action"]["key"]] if duplicate else expected["delta"]
            journal.extend(wanted["delta"])
        if step["actual"] != wanted:
            return f"unexpected {variant} observation at {call}"
    return None


def _collect(sources, reference, plan, points):
    records, corpus = [], {}
    boundaries, replays = {}, {}
    for language, source in sources.items():
        corpus[language] = {}
        if language not in GROUPS["base"]:
            boundaries[language] = extra.boundary(source)
            replays[language] = {}
        for variant in RESERVE.variants:
            result = run_sample(source, variant, reference, plan, RESERVE.traces)
            corpus[language][variant] = {k: v for k, v in result.items() if k not in ("records", "failures")}
            corpus[language][variant]["corpus_issue"] = _corpus_issue(result)
            if language in points:
                summary = corpus[language][variant]
                summary["checkpoint"] = checkpoints.summary(points[language], result["records"])
                # Retain actual visits in corpus order, including absent and repeated visits.
                summary["entry_points"] = [(r["observation"] or {}).get("points") for r in result["records"]]
            if language in replays and variant in SEEDS:
                replays[language][variant] = extra.replay(source, result, reference, plan, points[language])
            for case, (target, names, _) in CASES.items():
                if variant == target:
                    records.append(_record(result, case, names))
    return dict(run=uuid4().hex, corpus=corpus, records=records, boundaries=boundaries, replays=replays,
                profiles=[profile.probe(sources, value) for value in profile.PROBES])


def _require(actual, expected, field):
    # Compare JSON types too, including nested booleans versus integers.
    if fingerprint(actual) != fingerprint(expected):
        raise ValueError(f"unexpected {field}")


def _check_corpus(summary, variant):
    failed = FAILURES[variant]
    missing = variant == MISSING
    expected = dict(traces=258, steps=726, observed_steps=726,
                    failed_traces=failed, unknown_traces=258 if missing else 0,
                    completed_traces=0 if missing else 258,
                    status="unknown" if missing else "violated" if failed else "satisfied",
                    reason=NO_JOURNAL if missing else None, first_failure=None)
    if summary["corpus_issue"] is not None:
        raise ValueError(summary["corpus_issue"])
    if failed:
        seed = SEEDS[variant]
        duplicate = variant == DUPLICATE
        expected["first_failure"] = dict(**seed, trace=RESERVE.traces.index(seed["steps"]) + 1, step=2,
                                         field="delta" if duplicate else "reply",
                                         expected=[] if duplicate else "conflict",
                                         observed=["A"] if duplicate else "reserved")
    for key, value in expected.items():
        _require(summary[key], value, f"{variant}.{key}")


def _check_entries(summary, point, plan):
    visits = summary.get("entry_points")
    expected = [(i, j, row) for i, trace in enumerate(RESERVE.traces, 1)
                for j, row in enumerate(plan[trace_key(trace)], 1)]
    if not isinstance(visits, list) or len(visits) != len(expected):
        summary["checkpoint"] = dict(checkpoints.summary(point, []), reason="incomplete entry observations")
        raise ValueError("incomplete entry observations")
    records = [dict(trace=i, step=j, expected=row, observation=dict(points=values))
               for (i, j, row), values in zip(expected, visits, strict=True)]
    checked = checkpoints.summary(point, records)
    claimed = summary.get("checkpoint")
    summary["checkpoint"] = checked
    if checked["status"] != "satisfied":
        raise ValueError(checked["reason"])
    _require(claimed, checked, "entry checkpoint")


def _check_case(record, run, case, plan):
    variant, names, status = CASES[case]
    trace, actions = _trace(names)
    _require(record["method"], "bounded-samples", "method")
    _require(record["scope"], dict(operation=RESERVE.operation, variant=variant, trace=trace), "scope")
    _require(record["run"], run, "observation run")
    _require(record["status"], status, "status")
    _require(record["reason"], NO_JOURNAL if variant == MISSING else None, "reason")
    # These traces touch only A. Check both snapshots, the raw reply and the journal,
    # even when the expected decision is a violation or an unavailable observation.
    for step, (row, action, expected) in enumerate(
            zip(record["steps"], actions, plan[trace_key(actions)], strict=True), 1):
        packet = row.get("observation")
        try:
            if not isinstance(packet, dict):
                raise ValueError("missing case observation")
            validate_packet(packet, "observe", run, trace=trace, step=step, call=f"{trace}:{step}", complete=True)
        except ValueError as error:
            record.update(status="unknown", reason=str(error))
            row["actual"] = {}
            row["checks"] = {field: dict(status="unknown", reason=str(error))
                             for field in ("before", "after", "reply", "delta")}
            raise
        _require([row["trace"], row["step"], row["action"]], [trace, step, action], "call")
        _require(row["expected"], expected, "reference transition")
        actual = dict(before=dict(stock=3, accepted={}) if step == 1 else dict(stock=2, accepted={"A": 1}),
                      after=dict(stock=2, accepted={"A": 1}),
                      reply="conflict" if names[step - 1] == "A2" else "reserved")
        checks = {key: dict(status="satisfied") for key in actual}
        facts = {"old.Stock": 3 if step == 1 else 2, "old.Units": step - 1, "old.Other": 0,
                 "new.Stock": 2, "new.Units": 1, "new.Other": 0}
        for field, expected_value, affected in (("facts", facts, ("before", "after")),
                                                ("reply", actual["reply"], ("reply",))):
            if fingerprint(packet.get(field)) != fingerprint(expected_value):
                reason = f"missing or inconsistent {field}"
                record.update(status="unknown", reason=reason)
                for name in affected:
                    row["actual"].pop(name, None)
                    row["checks"][name] = dict(status="unknown", reason=reason)
                raise ValueError(reason)
        if variant == MISSING:
            if {"events", "delta", "events_before"}.intersection(packet):
                raise ValueError("expected an absent journal")
            checks["delta"] = dict(status="unknown", reason=NO_JOURNAL)
        else:
            duplicate = variant == DUPLICATE and step == 2
            before = [] if step == 1 else ["A"]
            actual["delta"] = ["A"] if step == 1 or duplicate else []
            try:
                if "events_before" not in packet:
                    raise ValueError("missing pre-call journal")
                _events(packet, before)
            except ValueError as error:
                # In a saved report the raw packet takes precedence over its claimed
                # verdict. Keep the separately verified reply when the journal is lost.
                record.update(status="unknown", reason=str(error))
                row["actual"].pop("delta", None)
                row["checks"]["delta"] = dict(status="unknown", reason=str(error))
                raise
            _require(packet["events"], before + actual["delta"], "journal")
            _require(packet["delta"], actual["delta"], "delta")
            checks["delta"] = dict(status="violated" if duplicate else "satisfied")
        _require(row["actual"], actual, "observed state")
        _require(row["checks"], checks, "field checks")


def _check_profiles(probes, inputs, seen, issues, label):
    languages = tuple(inputs["programs"])
    for probe, value in zip(probes, profile.PROBES, strict=True):
        _require(probe["input"], value, "profile input")
        _require(probe["attempts"], len(languages), "profile attempts")
        _require([probe["scope"], probe["protocol"]], [profile.SCOPE, 1], "profile scope or protocol")
        _require(sorted(probe["results"]), sorted(languages), "profile observers")
        # JSON object order is immaterial. The protocol defines the order of observers.
        results = [probe["results"][lang] for lang in languages]
        verified_calls = sum(item.get("observation") is not None for item in results)
        reason = next((r["reason"] for r in results if r.get("reason")), None)
        claimed = [probe["method"], probe["calls"], probe["status"], probe["reason"]]
        expected = [profile.METHOD, verified_calls, "unknown" if reason else "satisfied", reason]
        damaged = False
        for lang, result in zip(languages, results, strict=True):
            try:
                _unique(result["run"], seen)
                if result.get("reason"):
                    raise ValueError(result["reason"])
                _require([result["observer"], result["sha256"], result["status"], result["reason"]],
                         [lang, inputs["programs"][lang]["source"], "satisfied", None], "profile observation")
                profile.check_response(result["observation"], result["run"], value)
            except (ValueError, KeyError, TypeError, AttributeError) as error:
                damaged |= result.get("status") != "unknown" or not result.get("reason")
                result.update(status="unknown", reason=str(error))
                issues[lang].append(f"{label} profile: {error}")
        reason = next((r["reason"] for r in results if r.get("reason")), None)
        probe.update(calls=verified_calls, status="unknown" if reason else "satisfied", reason=reason)
        # Missing raw data affects only its own observer. A changed aggregate
        # without an identifiable broken observation remains a group error.
        if not damaged:
            _require(claimed, expected, "profile result")


def _unique(run, seen):
    if not isinstance(run, str) or not run or run in seen:
        raise ValueError("missing or repeated run ID")
    seen.add(run)


def _revoke_replay(run, reproduced, language, variant):
    reproduced[language].discard(variant)
    replays = run.get("replays")
    per_language = replays.get(language) if isinstance(replays, dict) else None
    if isinstance(per_language, dict) and isinstance(per_language.get(variant), dict):
        per_language[variant]["credited"] = False


def _score(runs, inputs, reference, plan, points):
    languages = tuple(inputs["programs"])
    issues = {lang: [] for lang in languages}
    reproduced = {lang: set(SEEDS) for lang in languages if lang not in GROUPS["base"]}
    pairs = {(lang, case): dict(language=lang, case=case, expected=status, errors=[])
             for lang in languages for case, (_, _, status) in CASES.items()}
    errors, seen = [], set()
    if not isinstance(runs, list):
        runs = []
    if len(runs) != 2:
        errors.append("expected two runs")
    for i in range(2):
        label = f"run {i + 1}"
        run = runs[i] if i < len(runs) and isinstance(runs[i], dict) else {}
        try:
            _unique(run.get("run"), seen)
        except ValueError as error:
            for seeds in reproduced.values():
                seeds.clear()
            for pair in pairs.values():
                pair["errors"].append(f"{label}: {error}")
            continue
        try:
            _check_profiles(run["profiles"], inputs, seen, issues, label)
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            for problems in issues.values():
                problems.append(f"{label} profile: {error}")
        corpus = {}
        for language in languages:
            for variant in RESERVE.variants:
                verified = False
                try:
                    summary = run["corpus"][language][variant]
                    _unique(summary["run"], seen)
                    _require([summary["observer"], summary["variant"], summary["sha256"], summary["reference"]],
                             [language, variant, inputs["programs"][language]["source"], inputs["reference"]],
                             "corpus identity")
                    if summary["execution_error"] is not None:
                        raise ValueError(summary["execution_error"])
                    # A different trace can fail without changing this pair's observations.
                    corpus[language, variant] = summary["run"]
                    _check_corpus(summary, variant)
                    if language in points:
                        point = points[language]
                        if not point:
                            raise ValueError("missing entry checkpoint")
                        _check_entries(summary, point, plan)
                    verified = True
                except (ValueError, KeyError, TypeError, AttributeError) as error:
                    reason = f"{label} {language} {variant}: {error}"
                    errors.append(reason)
                    issues[language].append(reason)
                if language in reproduced and variant in SEEDS:
                    try:
                        replay = run["replays"][language][variant]
                        _unique(replay["run"], seen)
                        if not verified:
                            raise ValueError("missing or unverified corpus result")
                        extra.check_replay(replay, summary, inputs, reference, plan, language, variant,
                                           points[language])
                    except (ValueError, KeyError, TypeError, AttributeError) as error:
                        _revoke_replay(run, reproduced, language, variant)
                        issues[language].append(f"{label} replay {variant}: {error}")
            if language in reproduced:
                record = None
                try:
                    record = run["boundaries"][language]
                    _unique(record["run"], seen)
                    _require([record[k] for k in ("method", "observer", "sha256")],
                             [extra.METHOD, language, inputs["programs"][language]["source"]],
                             "boundary identity")
                    if record.get("observation") is None and record.get("reason"):
                        raise ValueError(record["reason"])
                    extra.check_boundary(record["observation"], record["run"], language)
                    _require([record["status"], record["reason"]], ["satisfied", None], "boundary result")
                except (ValueError, KeyError, TypeError, AttributeError) as error:
                    if isinstance(record, dict):
                        state = "violated" if isinstance(error, extra.BoundaryMismatch) else "unknown"
                        record.update(status=state, reason=str(error))
                    issues[language].append(f"{label} boundary: {error}")
        rows = run.get("records")
        indexed = {}
        for row in rows if isinstance(rows, list) else []:
            key = (row.get("language"), row.get("case")) if isinstance(row, dict) else ()
            if not all(isinstance(part, str) for part in key) or key not in pairs:
                errors.append(f"{label}: unexpected record")
                continue
            indexed.setdefault(key, []).append(row)
        for key, pair in pairs.items():
            language, case = key
            try:
                if len(indexed.get(key, [])) != 1:
                    raise ValueError("missing or duplicate record")
                sample = corpus.get((language, CASES[case][0]))
                if not sample:
                    raise ValueError("invalid or incomplete corpus")
                row = indexed[key][0]
                _check_case(row, sample, case, plan)
                if language in points:
                    checked = checkpoints.summary(points[language], row["steps"])
                    if checked["status"] != "satisfied":
                        row.update(status=checked["status"], reason=checked["reason"])
                        raise ValueError(checked["reason"])
            except (ValueError, KeyError, TypeError, AttributeError) as error:
                pair["errors"].append(f"{label}: {error}")
                # A replay cannot outlive the original case that supplied its prefix.
                variant = CASES[case][0]
                if language in reproduced and variant in SEEDS:
                    _revoke_replay(run, reproduced, language, variant)
    matched = sum(not pair["errors"] for pair in pairs.values())
    by_language = {}
    for lang in languages:
        completed = sum(not pairs[lang, case]["errors"] for case in CASES)
        problems = issues[lang]
        by_language[lang] = dict(status="valid" if completed == len(CASES) and not problems else "unknown",
                                 matched=completed, total=len(CASES), errors=problems,
                                 reason=next(iter(problems), None if completed == len(CASES) else "incomplete pairs"))
        if lang in reproduced:
            by_language[lang]["reproduced"] = dict(matched=len(reproduced[lang]), total=len(SEEDS))
        errors.extend(f"{lang} {message}" for message in problems if message not in errors)
    valid = matched == len(pairs) and not errors
    return dict(status="valid" if valid else "unknown", score=dict(matched=matched, total=len(pairs)),
                pairs=list(pairs.values()), errors=errors, languages=by_language,
                reason=None if valid else next(iter(errors), "incomplete or unexpected pairs"))


def _changes(before, after):
    languages = after["programs"]
    try:
        changes = {lang: program_changes(before["programs"][lang], after["programs"][lang])
                   for lang in languages}
        old, new = before["model"], after["model"]
        reference, _ = rule_delta(old, new)
        reference["implementation_changed"] = old["implementation"] != new["implementation"]
        a, b = old["requirements"], new["requirements"]
        reference["changed_requirements"] = sorted(n for n in a.keys() | b.keys() if a.get(n) != b.get(n))
        return dict(changes, reference=reference)
    except (AttributeError, KeyError, TypeError) as error:
        raise ValueError("invalid saved revisions") from error


def qualify(args):
    local = dict(ci_eligible=False, code_checked=False)
    group = args.group or "base"
    languages = GROUPS[group]
    if args.timeout_ms is not None and (group == "base" or not 1 <= args.timeout_ms <= 90000):
        raise ValueError("--timeout-ms requires additional adapters and a limit of 1–90000")
    timeout_ms = args.timeout_ms or 10000
    for name in GROUPS["all"]:
        if (getattr(args, name) is not None) != (name in languages):
            mode = "requires" if name in languages else "does not accept"
            raise ValueError(f"group {group} {mode} --{name.replace('_', '-')}")

    if args.profile is not None:
        if args.reference or args.requirements:
            raise ValueError("--profile is independent of reserve rules")
        try:
            value = decode(args.profile.encode("utf-8"))
            profile.validate(value)
        except (ValueError, RecursionError) as error:
            return dict(local, method=profile.METHOD, protocol=1, scope=profile.SCOPE,
                        status="invalid", reason=str(error), attempts=0, calls=0, results={})
    elif not args.reference or not args.requirements:
        raise ValueError("qualification requires reference and --requirements")

    names = languages if args.profile is not None else (*languages, "reference", "requirements")
    raw = {name: getattr(args, name).read_bytes() for name in names}
    files = {name: sha256(data).hexdigest() for name, data in raw.items()}
    changed = []
    if args.check is not None:
        saved = decode(args.check.read_bytes())
        if (saved.get("method") != METHOD or not isinstance(saved.get("inputs"), dict)
                or not isinstance(saved["inputs"].get("files"), dict)):
            raise ValueError("expected a qualification report")
        # Older base reports predate groups. Check their verifier revision for staleness.
        if saved.get("group", "base") != group:
            raise ValueError("qualification group changed")
        changed = [name for name in names if saved["inputs"]["files"].get(name) != files[name]]
    try:
        sources = {lang: parse_source(getattr(args, lang), data=raw[lang]) for lang in languages}
        programs = {lang: _program(source, lang) for lang, source in sources.items()}
        if args.profile is not None:
            with adapters(sources, programs, timeout_ms) as bound:
                return dict(local, **profile.probe(bound, value))
        reference = expand(parse_source(args.reference, data=raw["reference"]), args.requirements,
                           requirements_data=raw["requirements"])
    except (ValueError, RecursionError) as error:
        if changed:
            return dict(local, method=METHOD, status="stale", changed_files=changed, checked_saved=True,
                        reason=f"changed inputs cannot be checked: {error}")
        raise
    plan = expectations(reference)
    points = {k: checkpoints.binding(v) for k, v in sources.items() if k not in GROUPS["base"]}
    inputs = dict(programs=programs, reference=reference["fingerprint"], protocol=1,
                  files=files, model=reference["inputs"],
                  environment=fingerprint(environment()), profile=profile.METHOD)
    if group != "base":
        inputs["timeout_ms"] = timeout_ms
    report = dict(local, method=METHOD, group=group, scope="two sequential reserve/v1 runs", inputs=inputs,
                  reference=reference["fingerprint"], owner_decision=reference["owner_decision"],
                  checked_saved=args.check is not None, assumptions=["trusted local adapters",
                  "synchronous calls" if group == "base" else "sequential calls with observation after completion"])
    if args.check is not None:
        if fingerprint(saved["inputs"]) != fingerprint(inputs) or saved.get("reference") != report["reference"]:
            return dict(report, status="stale", reason="reference, program, environment or verifier changed",
                        changed_files=changed, changes=_changes(saved["inputs"], inputs))
        for key in ("group", "scope", "assumptions", "ci_eligible", "code_checked", "owner_decision"):
            if fingerprint(saved.get(key)) != fingerprint(report[key]):
                return dict(report, status="invalid", reason=f"unexpected saved {key}")
        runs = saved.get("runs")
    else:
        runs = []
        for _ in range(2):
            with adapters(sources, programs, timeout_ms) as bound:
                runs.append(_collect(bound, reference, plan, points))
    return dict(report, runs=runs, **_score(runs, inputs, reference, plan, points))
