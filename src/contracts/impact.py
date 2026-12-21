"""Local impact of a changed reserve rule. Plans and saved reports never select code."""
from hashlib import sha256
from importlib.metadata import version

from . import impact_graph as graph, impact_runs as runs
from .accept_plan import Snapshot, _observer, _read, validate, verifier_revision
from .evidence import fingerprint, runtime_identity
from .expand import INITIAL, PROFILE, _requirements, _transition, source_revisions
from .protocol import decode
from .reserve import environment
from .source import MissingDependency, parse_source

METHOD = "reserve-impact"
REQUIRED = {"REQ-1", "REQ-2", "REQ-3", "INV-1"}


def _snapshot(args):
    folder = args.plan.parent
    if args.program.resolve().is_relative_to(folder.resolve()):
        raise ValueError("use a separate trusted program outside the reference folder")
    files = {"plan": _read(args.plan), "reference": _read(folder / "reserve.py"),
             "requirements": _read(folder / "requirements.json"), "artifact": _read(args.program)}
    try:
        files["inventory"] = _read(folder / "dependencies.json")
    except (OSError, ValueError):
        files["inventory"] = b""
    return files


def _examples(source, bindings):
    contract = source.single()
    descriptions, _ = source_revisions(source)
    result = {}
    for case, trace in zip(runs.CASES, runs.TRACES, strict=True):
        state = dict(INITIAL, rejected={}) if contract.id == "reserve/v2" else INITIAL
        rows = result[case] = []
        for i, action in enumerate(trace):
            row = _transition(contract, contract.order(), bindings, descriptions, state, action, i == 0)
            rows.append({key: row[key] for key in ("before", "action", "rule", "line", "status",
                                                  "reason", "after", "reply", "delta") if key in row})
            if row["status"] != "valid":
                break
            state = row["after"]
    return result


def _inventory(data):
    try:
        return decode(data)
    except (ValueError, RecursionError):
        return {}


def _planned_cases(plan):
    # v1 uses a fixed four-case slice of the full acceptance plan. The
    # proposed v2 enumerates its cases explicitly. Never shrink this slice.
    cases = list(runs.CASES)
    if plan["operation"] == "reserve/v2":
        coverage = plan.get("coverage")
        requested = coverage.get("traces") if isinstance(coverage, dict) else None
        if (not isinstance(requested, list) or not all(isinstance(s, str) and s for s in requested)
                or len(set(requested)) != len(requested)):
            raise ValueError("expected distinct trace names")
        cases.extend(case for case in requested if case not in cases)
    return cases


def _coverage(files, plan, contract, items, bindings):
    inventory = _inventory(files["inventory"])
    if inventory.get("operations") != ["reserve"]:
        return dict(scope="suite", reason="missing or incomplete operation inventory")
    clauses = {r.name for r in contract.rules.values() if r.guard}
    links = {item["id"]: name for name, item in bindings.items()}
    goals = [f"{contract.id}/{name}" for name in contract.rules]
    if (clauses != REQUIRED or set(bindings) != REQUIRED or set(items) != REQUIRED
            or inventory.get("links") != links or links != {n: n for n in REQUIRED}
            or set(inventory) != {"links", "operations"} or plan.get("obligations") != goals
            or set(contract.rules) != REQUIRED | {"initial", "other"}):
        return dict(scope="operation", reason="incomplete requirement or obligation links")
    if contract.id == "reserve/v2" and not set(runs.CASES).issubset(plan["coverage"]["traces"]):
        return dict(scope="operation", reason="incomplete change corpus")
    return None


def _review_issue(files, program, reference):
    """Keep local dependency diagnostics even when the baseline needs fresh review."""
    if reference.single().id == "reserve/v1":
        baseline = {name: sha256(files[key]).hexdigest() for name, key in
                    (("reserve.py", "reference"), ("reserve.ts", "typescript"), ("requirements.json", "requirements"))}
        try:
            validate(Snapshot(dict(baseline=baseline, verifier=verifier_revision()), files["plan"], {}, {}))
        except ValueError as error:
            return str(error)
    if program.language == "typescript":
        reference = parse_source("reserve.ts", data=files["typescript"])
    if program.single().id != reference.single().id or graph.rule_inputs(program) != graph.rule_inputs(reference):
        return "candidate annotations differ from the reference"
    if _observer(program) != _observer(reference):
        return "candidate observer or signature differs from the reference"
    return None


def _inputs(files, plan, reference, program, bindings, examples, body):
    lang = program.language
    coverage = plan.get("coverage", {})
    if not isinstance(coverage, dict):
        raise ValueError("expected plan coverage")
    versions = {name: version(name) for name in
                ("tree-sitter", "tree-sitter-python", "tree-sitter-" + lang, "z3-solver")}
    policy = {k: v for k, v in plan.items() if k not in ("coverage", "assumptions", "obligations")}
    inputs = {k: sha256(v).hexdigest() for k, v in files.items()}
    inputs.update(contract=fingerprint([plan["operation"], plan.get("revision")]),
                  program_contract=fingerprint(program.single().id),
                  policy=fingerprint(policy), assumptions=fingerprint(plan.get("assumptions")),
                  profile=fingerprint([PROFILE, coverage.get("profile"), plan.get("protocol")]),
                  corpus=fingerprint([coverage, runs.TRACES]), table=fingerprint(examples),
                  interpreter=fingerprint([graph.module_digest("expand", "source", "predicate"), versions]),
                  adapter=graph.module_digest("protocol", "samples", "impact_runs"),
                  observer=fingerprint([chunk.hex() for chunk in _observer(program)]),
                  translator=graph.module_digest("impact_graph", "code_ir"),
                  environment=fingerprint([environment(), runtime_identity(lang), versions]),
                  implementation=source_revisions(program)[1]["implementation"],
                  links=fingerprint([inputs["inventory"], plan.get("obligations")]),
                  verifier=fingerprint([graph.module_digest("impact", "evidence"), verifier_revision()]))
    inputs["operation-model"] = fingerprint(body["operations"])
    inputs["program-rules"] = fingerprint(graph.rule_inputs(program))
    inputs.update({"rule:" + name: fingerprint(v) for name, v in graph.rule_inputs(reference).items()})
    inputs.update({"annotation:" + name: fingerprint(v) for name, v in graph.rule_inputs(program).items()})
    inputs.update({"requirement:" + name: fingerprint(item) for name, item in bindings.items()})
    return inputs


def _manifest(args):
    files = _snapshot(args)
    plan = decode(files["plan"])
    reference = parse_source("reserve.py", data=files["reference"])
    program = parse_source(args.program, data=files["artifact"])
    contract = reference.single()
    language = program.language
    if (contract.id not in {"reserve/v1", "reserve/v2"} or contract.id != plan.get("operation")
            or contract.function != "reserve" or program.single().function != contract.function
            or language not in {"python", "typescript"} or not isinstance(plan.get("languages"), list)
            or contract.id == "reserve/v2" and language != "python"
            or language not in plan["languages"] or plan.get("runs") != 2 or plan.get("method") != runs.METHOD
            or type(plan.get("protocol")) is not int or plan["protocol"] != 1):
        raise ValueError("expected a compatible reserve review plan, reference and program")
    if contract.id == "reserve/v1":
        files["typescript"] = _read(args.plan.parent / "reserve.ts")
    for source in (reference, program):
        source.require_unique_entry(source.single())
    items, bindings, _ = _requirements(files["requirements"], REQUIRED, contract.id)
    planned = _planned_cases(plan)
    fallback = _coverage(files, plan, contract, items, bindings)
    examples = _examples(reference, bindings)
    body = graph.inspect_body(program)
    inputs = _inputs(files, plan, reference, program, bindings, examples, body)
    edges = graph.dependencies(contract, examples, program.single())
    for case in planned:
        if case not in examples:
            edges["sample:" + case] = ["corpus", "contract", "links", "execution"]
            edges["review"].append("sample:" + case)
    if "typescript" in files:
        edges["review"].append("typescript")
    manifest = dict(operation=contract.id, language=language, inputs=inputs, dependencies=edges,
                    program_rules=graph.rule_inputs(program), program_contract=program.single().id,
                    reference_rules=graph.rule_inputs(reference), planned_cases=planned,
                    fallback=fallback, review_issue=_review_issue(files, program, reference), examples=examples)
    return manifest, program, body


def _history(path):
    saved = decode(path.read_bytes())
    manifest = saved.get("manifest")
    if (saved.get("method") != METHOD or not isinstance(manifest, dict)
            or fingerprint(manifest) != saved.get("revision")
            or not isinstance(manifest.get("inputs"), dict)
            or (manifest.get("fallback") is not None and
                (not isinstance(manifest["fallback"], dict)
                 or manifest["fallback"].get("scope") not in ("suite", "operation")
                 or not isinstance(manifest["fallback"].get("reason"), str)))
            or not isinstance(manifest.get("program_rules"), dict)
            or fingerprint(manifest["program_rules"]) != manifest["inputs"].get("program-rules")
            or not isinstance(manifest.get("reference_rules"), dict)
            or not isinstance(manifest.get("examples"), dict)
            or fingerprint(manifest["examples"]) != manifest["inputs"].get("table")
            or not isinstance(manifest.get("dependencies"), dict)
            or not all(isinstance(v, list) and all(isinstance(dep, str) for dep in v)
                       for v in manifest["dependencies"].values())):
        raise ValueError("inconsistent previous impact manifest")
    return saved


def _compare(previous, manifest):
    before = previous["manifest"]
    changes = graph.affected(before, manifest)
    old, new = before["inputs"], manifest["inputs"]
    changes.update(revision=previous["revision"], inputs=old,
                   status="unchanged" if previous["revision"] == fingerprint(manifest) else "stale",
                   implementation_changed=old.get("implementation") != new["implementation"],
                   examples={case: dict(before=before["examples"].get(case), after=rows)
                             for case, rows in manifest["examples"].items()})
    # Keep graph invalidations even when a legacy point cannot be translated.
    for field, names, source in (("program_rules", "changed_rules", "artifact"),
                                 ("reference_rules", "changed_reference_rules", "reference")):
        prior, current = before[field], manifest[field]
        changes[field] = {}
        uncertain = []
        for name in graph.changes(prior, current):
            a, b = prior.get(name), current.get(name)
            if isinstance(a, dict) and b and a.get("kind") == "assert" and dict(a, point=b["point"]) == b:
                point = a.get("point")
                if isinstance(point, int) or (isinstance(point, list) and point and isinstance(point[0], int)):
                    if old.get(source) != new[source]:
                        uncertain.append(name)
                    continue
            changes[field][name] = dict(before=a, after=b)
        changes[names] = sorted(changes[field])
        if uncertain:
            changes[field + "_comparison"] = dict(status="unknown", rules=uncertain,
                                                 reason="legacy checkpoint positions cannot be compared")
    return changes


def impact(args):
    previous = _history(args.previous or args.check) if args.previous or args.check else None
    local = dict(method=METHOD, ci_eligible=False, code_checked=False, owner_decision=dict(status="pending"),
                 decision_reused=False, checked_saved=bool(args.check), scope="four reserve examples, control")
    try:
        manifest, program, body = _manifest(args)
    except (OSError, ValueError, RecursionError) as error:
        try:
            inventory = _inventory(_read(args.plan.parent / "dependencies.json"))
        except (OSError, ValueError):
            inventory = {}
        scope = "operation" if inventory.get("operations") == ["reserve"] else "suite"
        if not previous and not isinstance(error, MissingDependency):
            raise
        result = dict(local, status="invalid", reason=str(error), rerun=dict(scope=scope, reason=str(error)))
        if previous:
            records = {key: dict(status="stale", reason=str(error))
                       for key in previous["manifest"]["dependencies"]}
            result.update(status="stale", previous=dict(revision=previous["revision"], status="stale",
                                                        stale=records, independent_local_only=[]))
        return result
    revision = fingerprint(manifest)
    prior = _compare(previous, manifest) if previous else None
    changed = prior is not None and prior["status"] == "stale"
    fallback = manifest["fallback"]
    if prior and previous["manifest"].get("fallback"):
        old = previous["manifest"]["fallback"]
        if not fallback or old.get("scope") == "suite":
            fallback = old
    if fallback and prior:
        prior["independent_local_only"] = []
        for name in previous["manifest"]["dependencies"]:
            prior["stale"].setdefault(name, dict(status="stale", reason=fallback["reason"]))
    outstanding = sorted(set(manifest["planned_cases"]) - set(runs.CASES))
    report = dict(local, manifest=manifest, revision=revision, code=body, previous=prior,
                  rerun=fallback or dict(scope="affected" if changed else "none",
                                         records=sorted(prior["stale"]) if prior else []))
    if outstanding and not fallback:
        report["rerun"] = dict(scope="operation", reason="unsupported planned traces", traces=outstanding)
    if args.check:
        attempts = previous.get("runs")
    else:
        attempts = [runs.execute(program, revision, manifest["examples"]) for _ in range(2)]
    # A previous gap expands the rerun, not the current run's missing evidence.
    unavailable = manifest["fallback"]["reason"] if manifest["fallback"] else manifest["review_issue"]
    score = runs.score(attempts, revision, manifest, stale=changed and bool(args.check),
                       unavailable=unavailable)
    report.update(runs=attempts, repeatability=score)
    errors = [error for pair in score["pairs"].values() for error in pair["errors"]]
    try:
        if fingerprint(_manifest(args)[0]) != revision:
            raise ValueError("inputs changed during impact review")
    except (ValueError, OSError, RecursionError) as error:
        report["rerun"] = dict(scope="suite", reason=str(error))
        return dict(report, status="stale", reason=str(error), repeatability=runs.score(
            [], revision, manifest, stale=True))
    current = score["status"]
    return dict(report, current_status=current, status="stale" if changed else current,
                reason="previous evidence refers to different inputs" if changed else next(iter(errors), None))
