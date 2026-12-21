"""One fixed candidate for two trusted local reserve programs."""
from datetime import datetime, timezone
from hashlib import sha256
from uuid import uuid4

from .evidence import fingerprint, identity, runtime_identity
from .expand import ACTIONS_BY_NAME, expand, rule_delta, source_revisions
from .protocol import decode
from .reserve import environment, expectations, run_sample
from .samples import RESERVE, select
from .source import parse_source

METHOD = "reserve-comparison"
LANGUAGES = ("python", "typescript")
ASSUMPTIONS = ["trusted local adapters", "sequential synchronous calls"]
PROTOCOL = 1
SEEDS = {
    "duplicate-event": dict(id="reserve/v1/INV-1", cause="duplicate-event",
                            steps=[ACTIONS_BY_NAME["A1"], ACTIONS_BY_NAME["A1"]]),
    "ignore-conflict": dict(id="reserve/v1/REQ-2", cause="ignore-conflict",
                            steps=[ACTIONS_BY_NAME["A1"], ACTIONS_BY_NAME["A2"]]),
}


def _reproduced(previous, repeat):
    first, again = previous["first_failure"], repeat["first_failure"]
    return bool(first and again and repeat["status"] == "violated" and
                all(first[k] == again[k] for k in ("id", "step", "cause", "field",
                                                    "steps", "expected", "observed")))


def _localize(source, result, reference, plan):
    expected = SEEDS[result["variant"]]
    observed = result["first_failure"]
    replay = reason = None
    if result["status"] == "unknown":
        reason = result["reason"]
    elif not observed:
        reason = "no failure observed"
    else:
        replay = run_sample(source, result["variant"], reference, plan, [result["reproducer"]["steps"]])
        replay["reproduced"] = _reproduced(result, replay)
        for key in expected:
            if observed[key] != expected[key]:
                reason = "unexpected " + key
                break
        if not reason and not replay["reproduced"]:
            reason = replay["reason"] or "failure not reproduced"
    return dict(expected=expected, observed=observed, replay=replay,
                credited=reason is None, reason=reason)


def _program(source, language):
    if source.language != language:
        raise ValueError(f"expected a {language} reserve program")
    if language in LANGUAGES:
        if select(source) is not RESERVE:
            raise ValueError(f"expected a {language} reserve program")
    else:
        from .runners import validate_entry
        validate_entry(source)
    _, revisions = source_revisions(source)
    contract = source.single()
    requires = {r.name for r in contract.rules.values() if r.kind == "requires"}
    dependencies = {}
    for rule in contract.rules.values():
        names = contract.ancestors(rule.name)
        if rule.kind == "ensures":
            names.update(requires)
        dependencies[f"{contract.id}/{rule.name}"] = sorted(f"{contract.id}/{n}" for n in names)
    return dict(**revisions, dependencies=dependencies, runtime=runtime_identity(language),
                verifier=identity(source, method=METHOD))


def _previous(path):
    if path is None:
        return None
    report = decode(path.read_bytes())
    inputs = report.get("inputs")
    if (report.get("method") != METHOD or not isinstance(inputs, dict)
            or fingerprint(inputs) != report.get("fingerprint")):
        raise ValueError("invalid previous comparison")
    return report


def program_changes(a, b):
    delta, rules = rule_delta(a, b)
    affected = {key for version in (a, b) for key, deps in version["dependencies"].items()
                if rules.intersection(deps)}
    return dict(**delta, dependents=sorted(affected.difference(rules)),
                source_changed=a["source"] != b["source"],
                implementation_changed=a["implementation"] != b["implementation"])


def _changes(old, current):
    before, after = old["inputs"], current["inputs"]
    try:
        programs = {lang: program_changes(before["programs"][lang], after["programs"][lang])
                    for lang in LANGUAGES}
    except (KeyError, TypeError, AttributeError) as error:
        raise ValueError("invalid saved revisions") from error
    return dict(run=old.get("run"), status="unchanged" if before == after else "stale",
                reference_changed=before.get("reference") != after["reference"], programs=programs)


def _reproducer(revision, language, variant, steps):
    return dict(variant=variant, steps=steps, fingerprint=fingerprint([revision, language, variant, steps]))


def _prefixes(old, variants):
    """Treat the report as data. Verify all selected prefixes before starting either process."""
    prefixes = {}
    domain = {fingerprint(trace) for trace in RESERVE.traces}
    try:
        for language in LANGUAGES:
            for variant in variants:
                result = old["results"][language][variant]
                saved = result["reproducer"]
                steps = saved["steps"]
                if (saved != _reproducer(old["fingerprint"], language, variant, steps)
                        or fingerprint(steps) not in domain or result["variant"] != variant):
                    return None
                if result["first_failure"]:
                    first = result["first_failure"]
                    if fingerprint(first["steps"]) != fingerprint(steps):
                        return None
                    if not all(k in first for k in ("id", "step", "cause", "field", "expected", "observed")):
                        raise ValueError("incomplete saved failure")
                prefixes[language, variant] = [steps]
    except (KeyError, TypeError) as error:
        raise ValueError("missing or invalid saved prefix") from error
    return prefixes


def _variants(requested, replay):
    if requested and requested != "all":
        return [requested]
    if replay is None:
        return RESERVE.variants if requested == "all" else ["control"]
    try:
        selected = [v for v in RESERVE.variants
                    if any(replay["results"][lang].get(v, {}).get("first_failure") for lang in LANGUAGES)]
    except (KeyError, TypeError, AttributeError) as error:
        raise ValueError("invalid saved results") from error
    if not selected:
        raise ValueError("no saved failure, select an explicit variant")
    return selected


def compare(args):
    old = _previous(args.replay or args.previous)
    replay = args.replay is not None
    variants = _variants(args.variant, old if replay else None)
    paths = {name: getattr(args, name) for name in ("reference", "requirements", *LANGUAGES)}
    raw = {name: path.read_bytes() for name, path in paths.items()}
    files = {name: sha256(data).hexdigest() for name, data in raw.items()}
    report = dict(method=METHOD, run=uuid4().hex, timestamp=datetime.now(timezone.utc).isoformat(),
                  scope="saved-prefix" if replay else "bounded-samples", ci_eligible=False,
                  code_checked=False, assumptions=ASSUMPTIONS,
                  files={k: str(v) for k, v in paths.items()}, results={}, scores={})
    if replay and files != old["inputs"].get("files"):
        return dict(report, status="stale", previous_run=old.get("run"),
                    reason="reference, requirements or program changed")

    reference = expand(parse_source(args.reference, data=raw["reference"]), args.requirements,
                       requirements_data=raw["requirements"])
    plan = expectations(reference)
    sources = {lang: parse_source(paths[lang], data=raw[lang]) for lang in LANGUAGES}
    programs = {lang: _program(source, lang) for lang, source in sources.items()}
    inputs = dict(programs=programs, files=files, reference=reference["fingerprint"],
                  assumptions=report["assumptions"], environment=fingerprint(environment()), protocol=PROTOCOL)
    revision = fingerprint(inputs)
    report.update(reference=reference, inputs=inputs, fingerprint=revision)
    if old:
        report["previous"] = _changes(old, report)
    if replay:
        prefixes = _prefixes(old, variants)
        if report["previous"]["status"] == "stale" or prefixes is None:
            return dict(report, status="stale", reason="verifier, runtime or saved inputs changed")

    runs = []
    for language, source in sources.items():
        results = report["results"][language] = {}
        for variant in variants:
            traces = prefixes[language, variant] if replay else RESERVE.traces
            result = run_sample(source, variant, reference, plan, traces)
            results[variant] = result
            runs.append(result)
            first = result["first_failure"]
            steps = first["steps"] if first else traces[0]
            result["reproducer"] = _reproducer(revision, language, variant, steps)
            if replay:
                saved = old["results"][language][variant]
                result.update(previous_run=saved.get("run"), reproduced=_reproduced(saved, result))
            elif variant in SEEDS:
                result["localization"] = _localize(source, result, reference, plan)
        measurements = [r["localization"] for r in results.values() if "localization" in r]
        if measurements:
            report["scores"][language] = dict(localized=sum(m["credited"] for m in measurements),
                                               total=len(measurements))
    reason = next((r["reason"] for r in runs if r["status"] == "unknown"), None)
    failed = any(r["status"] == "violated" for r in runs)
    return dict(report, status="unknown" if reason else "violated" if failed else "satisfied", reason=reason)
