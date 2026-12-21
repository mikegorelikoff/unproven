"""Local verification of a saved finite table. No program, generator or paths from JSON."""
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
import re
from uuid import uuid4

from .evidence import fingerprint, runtime_identity
from .graph_assumptions import PROTECTED, assess, invalidation, whole_replay
from .graph_input import normalize, require
from .graph_rules import PLAN, check, unknown
from .protocol import decode

STORY = "src/contracts/specs/story-graph.md"
STORY_FILE = Path(__file__).with_name("specs") / "story-graph.md"

ASSUMPTIONS_FILE = STORY_FILE.with_name("story-assumptions.md")

SCOPE = dict(subject="graph", method="finite-graph", scope="reserve/v1 reachable transitions")
CONTROLS = {
    "control": dict(status="satisfied", coverage=dict(
        states=8, transitions=48, matched=48, per_rule={"REQ-1": 10, "REQ-2": 20, "REQ-3": 8, "INV-1": 10})),
    "missing": dict(status="unknown", reason="missing edge", trace=["A2", "B1", "B4"]),
    "changed_meaning": dict(status="violated", obligation="INV-1", trace=["A1", "A1"],
                            field="emitted", expected=[], actual=["A"]),
    "new_revision": dict(status="stale", reason="revision", expected=1, actual=2),
}
ERRORS = (ValueError, KeyError, TypeError, AttributeError, RecursionError)


def _read(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("expected a regular file")
    return path.read_bytes()


def _versions(raw, controls, assumptions=PROTECTED, limit=48):
    modules = ("cli", "graph", "graph_input", "graph_rules", "graph_assumptions", "protocol", "predicate", "evidence")
    code = {m: sha256(Path(__file__).with_name(m + ".py").read_bytes()).hexdigest() for m in modules}
    return dict(artifact=sha256(raw).hexdigest(), plan=fingerprint(PLAN), verifier=fingerprint(code),
                runtime=runtime_identity("python"), requirements=sha256(STORY_FILE.read_bytes()).hexdigest(),
                assumptions=fingerprint(assumptions), protected=fingerprint(PROTECTED), limit=limit,
                assumptions_story=sha256(ASSUMPTIONS_FILE.read_bytes()).hexdigest(),
                controls=fingerprint(CONTROLS) if controls else None)


def _trial(raw, name, number, revision, session, run):
    # Reparse into a new table on each pass. No outcome is shared between trials.
    table, error = normalize(decode(raw))
    require(error is None, "control requires a current table")
    if name == "missing":
        table["transitions"] = [row for row in table["transitions"]
                                if not (row["before"] == [2, 1] and row["action"] == dict(key="B", units=4))]
    elif name == "changed_meaning":
        for row in table["transitions"]:
            if row["rule"] == "INV-1":
                row["emitted"] = [row["action"]["key"]]
    elif name == "new_revision":
        table["revision"] = 2
    return dict(SCOPE, session=session, run=run, case=name, number=number, revision=revision,
                table=fingerprint(table), result=check(table))


def _identifier(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{32}", value)


def _pairs(raw, revision, session, saved=None):
    seen = {session}
    pairs = {}
    stale = False
    if saved is not None:
        require(isinstance(saved, dict) and saved.keys() <= CONTROLS.keys(), "unexpected graph controls")
    for name, expected in CONTROLS.items():
        errors, runs = [], []
        prior = saved.get(name) if saved is not None else None
        attempts = prior.get("runs") if isinstance(prior, dict) else None
        if saved is not None and (not isinstance(attempts, list) or len(attempts) != 2):
            errors.append("expected two runs")
        else:
            for number in (1, 2):
                previous = attempts[number - 1] if saved is not None else None
                run = previous.get("run") if isinstance(previous, dict) else None
                if saved is None:
                    run = uuid4().hex
                if not _identifier(run) or run in seen:
                    errors.append(f"run {number}: missing or repeated identifier")
                    continue
                seen.add(run)
                current = _trial(raw, name, number, revision, session, run)
                runs.append(current)
                if saved is not None and previous.get("revision") != revision:
                    stale = True
                    errors.append(f"run {number}: stale inputs")
                elif saved is not None and fingerprint(previous) != fingerprint(current):
                    errors.append(f"run {number}: different graph observations, method or scope")
                if any(current.get(k) != v for k, v in SCOPE.items()):
                    errors.append(f"run {number}: wrong graph subject, method or scope")
                result = current["result"]
                if any(fingerprint(result.get(k)) != fingerprint(v) for k, v in expected.items()):
                    errors.append(f"run {number}: unexpected control result")
        pair = dict(expected=deepcopy(expected), runs=runs, errors=errors, matched=not errors)
        if saved is not None and not errors and fingerprint(pair) != fingerprint(prior):
            errors.append("altered pair summary")
            pair["matched"] = False
        pairs[name] = pair
    matched = sum(pair["matched"] for pair in pairs.values())
    status = "stale" if stale else "satisfied" if matched == len(CONTROLS) else "unknown"
    return dict(status=status, pairs=pairs, score=dict(matched=matched, total=len(CONTROLS)))


def _base(raw, inputs, assumptions):
    report = dict(SCOPE, plan=deepcopy(PLAN), story=STORY, inputs=inputs, revision=fingerprint(inputs),
                  assumptions=assumptions, protected=deepcopy(PROTECTED),
                  executed=False, code_checked=False, ci_eligible=False, owner_decision=dict(status="pending"))
    try:
        data = decode(raw)
        # Keep version diagnostics even if the new expansion has open obligations.
        origin = data.get("inputs")
        if ("table" in data and isinstance(origin, dict) and fingerprint(origin) == data.get("fingerprint")):
            report["origin"] = {k: origin[k] for k in ("rules", "implementation", "source",
                                                       "requirements", "verifier")}
        table, error = normalize(data)
        if error:
            return dict(report, **error)
        report.update(table=fingerprint(table), format="expand" if "table" in data else "research")
        table["limit"] = inputs["limit"]
        report.update(check(table))
        if "measurements" in report:
            assess(report, assumptions)
        return report
    except ERRORS as error:
        return dict(report, **unknown("incomplete graph: " + str(error)))


def _failure(controls, reason, status="unknown", **detail):
    if status == "stale" and "stale_goals" not in detail:
        detail.update(whole_replay())
    if controls:
        detail["score"] = dict(matched=0, total=len(CONTROLS))
    return dict(SCOPE, status=status, reason=reason, executed=False, code_checked=False, ci_eligible=False,
                **detail)


def _audit(path, report, raw, controls):
    try:
        saved = decode(_read(path), report=True)
        require(saved.get("method") == SCOPE["method"], "wrong method")
        if fingerprint(saved["inputs"]) != fingerprint(report["inputs"]):
            changed = sorted(k for k, v in report["inputs"].items()
                             if fingerprint(saved["inputs"].get(k)) != fingerprint(v))
            prior = saved.get("origin", {})
            origin = report.get("origin", {})
            if prior and origin:
                changed.extend(k for k in origin if fingerprint(prior.get(k)) != fingerprint(origin[k]))
            return _failure(controls, "graph inputs changed", "stale", changed=changed,
                            **invalidation(saved, report, changed))
        session = saved["run"]
        require(_identifier(session), "invalid graph session")
        result = dict(report, run=session)
        if controls and report["status"] == "satisfied":
            pairs = saved.pop("pairs")
            require(isinstance(pairs, dict), "missing or invalid graph pairs")
            # A partial report can be replayed. Validate its claim separately from re-scoring.
            matched = saved["score"]["matched"]
            require(type(matched) is int and 0 <= matched <= len(CONTROLS), "invalid graph score")
            result["score"] = dict(matched=matched, total=len(CONTROLS))
            if matched < len(CONTROLS):
                result["status"] = "unknown"
        header = dict(result, command="graph", local=True)
        require(fingerprint(saved) == fingerprint(header), "stored graph summary is inconsistent")
        if controls and report["status"] == "satisfied":
            result.update(_pairs(raw, report["revision"], session, pairs))
            require(result["score"]["matched"] <= matched, "stored graph score is inconsistent")
            if result["status"] != "satisfied":
                return dict(result, reason="unconfirmed graph pairs", audited=False)
        return dict(result, audited=True)
    except (*ERRORS, OSError) as error:
        return _failure(controls, "cannot verify graph archive: " + str(error))


def _snapshot(args):
    raw = _read(args.table)
    assumptions = deepcopy(PROTECTED) if args.assumptions is None else decode(_read(args.assumptions))
    limit = 48 if args.max_edges is None else args.max_edges
    return raw, assumptions, _versions(raw, args.controls, assumptions, limit)


def graph(args):
    try:
        raw, assumptions, inputs = _snapshot(args)
    except (OSError, ValueError, RecursionError) as error:
        return _failure(args.controls, str(error), "stale" if args.check else "unknown")
    report = _base(raw, inputs, assumptions)
    if args.controls and report["status"] != "satisfied":
        report["score"] = dict(matched=0, total=len(CONTROLS))
    if args.check:
        result = _audit(args.check, report, raw, args.controls)
    else:
        result = dict(report, run=uuid4().hex)
        if args.controls and report["status"] == "satisfied":
            result.update(_pairs(raw, report["revision"], result["run"]))
    try:
        if _snapshot(args)[2] == inputs:
            return result
    except (OSError, ValueError, RecursionError):
        pass
    return _failure(args.controls, "graph inputs changed during verification", "stale")
