"""One local, non-publishing acceptance experiment or a saved-data audit."""
from datetime import datetime, timezone
import json
import re
from uuid import uuid4

from . import accept_checks, accept_plan
from .evidence import fingerprint
from .predicate import MAX_INT
from .protocol import decode


def _outcome(report):
    for run in report["runs"]:
        if not isinstance(run, dict) or not isinstance(run.get("samples"), dict):
            continue
        for cases in run["samples"].values():
            if isinstance(cases, dict) and any(isinstance(s, dict) and s.get("execution_error") == "adapter timeout"
                                               for s in cases.values()):
                return "timeout"
    return "passed" if report["experiment_passed"] else "failed"


def _check_saved(saved, report):
    # A consistent archive is still not a fresh run. Never reissue its decision.
    issues = []
    checked = ("scope", "method", "inputs", "changes", "reference", "owner_decision",
               "ci_eligible", "code_checked", "score", "pairs", "errors", "status", "reason",
               "experiment_passed")
    for name in checked:
        if name not in saved or fingerprint(saved[name]) != fingerprint(report[name]):
            issues.append(f"saved {name} inconsistent with observations")
    if saved.get("checked_saved") is not False or saved.get("local") is not True or saved.get("command") != "accept":
        issues.append("expected a local acceptance session")
    try:
        if datetime.fromisoformat(saved.get("timestamp")).tzinfo is None:
            issues.append("missing timestamp zone")
    except (ValueError, TypeError):
        issues.append("invalid session timestamp")
    blind = saved.get("blind")
    if (not isinstance(blind, dict) or set(blind) != {"session", "outcome", "cost_micros"} or
            not isinstance(blind["session"], str) or not re.fullmatch("[0-9a-f]{32}", blind["session"]) or
            type(blind["cost_micros"]) is not int or not 0 <= blind["cost_micros"] <= MAX_INT or
            blind["outcome"] != _outcome(report)):
        issues.append("invalid blind session record")
    report["archive_issues"] = issues
    report["experiment_passed"] = False
    if saved.get("final_inputs") != report["inputs"]:
        report.update(status="stale", reason="missing or changed final inputs")
    elif not report["errors"]:
        if issues:
            raise ValueError(issues[0])
        report.update(status="valid", reason="archive consistent only; no new experiment")


def _experiment(args, report):
    saved = decode(args.check.read_bytes()) if args.check else None
    if saved is not None and (saved.get("method") != accept_plan.METHOD or not isinstance(saved.get("runs"), list) or
                              not isinstance(saved.get("inputs"), dict) or not saved.get("runs")):
        raise ValueError("empty or incomplete acceptance report")
    try:
        initial = accept_plan.snapshot(args.plan, args.build)
    except (OSError, ValueError) as exc:
        if saved is None:
            raise
        report.update(status="stale", reason=f"saved inputs unavailable: {exc}")
        return
    inputs = initial.versions
    report.update(inputs=inputs)
    if saved is not None and fingerprint(inputs) != fingerprint(saved["inputs"]):
        report.update(status="stale", previous_inputs=saved["inputs"], reason="saved inputs changed")
        return
    plan = accept_plan.validate(initial)
    trusted, build, changes, conflicts = accept_plan.programs(initial)
    report.update(changes=changes)
    if conflicts:
        report.update(status="invalid", reason="independent review required: " + ", ".join(conflicts))
        return
    if plan["require_manual"]:
        report.update(status="unknown", reason="missing independent manual decision")
        return
    if plan["require_code"]:
        report.update(status="unknown", reason="missing code translation: current operations and paths required")
        return
    reference, table = accept_plan.model(initial, trusted, plan)
    report.update(reference=reference["fingerprint"], owner_decision=reference["owner_decision"])
    if saved is not None and saved.get("reference") != report["reference"]:
        report.update(status="stale", reason="reference or verifier changed")
        return
    revision = fingerprint(dict(inputs=inputs, reference=reference["fingerprint"]))
    runs = saved["runs"] if saved is not None else [
        dict(accept_checks.collect(plan, trusted, build), revision=revision) for _ in range(plan["runs"])]
    report.update(runs=runs, **accept_checks.evaluate(plan, trusted, build, reference, table, runs,
                                                    saved=saved is not None, revision=revision))
    report["experiment_passed"] = report["status"] == "satisfied"
    if saved is not None:
        _check_saved(saved, report)
    try:
        final = accept_plan.snapshot(args.plan, args.build).versions
    except (OSError, ValueError) as exc:
        report.update(status="stale", reason=f"final inputs unavailable: {exc}", experiment_passed=False)
        return
    report.update(final_inputs=final)
    if final != inputs:
        changed = [key for key, value in final.items() if value != inputs[key]]
        report.update(status="stale", reason="inputs changed before decision: " + ", ".join(changed),
                      experiment_passed=False)


def accept(args):
    if args.check:
        if args.cost_micros is not None or args.blind_output:
            raise ValueError("--check does not start a session")
    elif args.cost_micros is None or not 0 <= args.cost_micros <= MAX_INT:
        raise ValueError("expected nonnegative --cost-micros within the portable integer range")
    if args.blind_output and any(args.blind_output.resolve().is_relative_to(root.resolve())
                                 for root in (args.plan.parent, args.build)):
        raise ValueError("blind output must be outside protected and build directories")
    report = dict(method=accept_plan.METHOD, scope="local reserve/v1 experiment",
                  timestamp=datetime.now(timezone.utc).isoformat(), checked_saved=args.check is not None,
                  ci_eligible=False, experiment_passed=False, code_checked=False,
                  owner_decision={"status": "pending"}, runs=[])
    if args.timeout:
        report.update(status="unknown", reason="session timeout")
    else:
        try:
            _experiment(args, report)
        except (OSError, ValueError, RecursionError) as exc:
            report.update(status="invalid", reason=str(exc), experiment_passed=False)
    if args.check is None:
        outcome = "timeout" if args.timeout else _outcome(report)
        blind = report["blind"] = dict(session=uuid4().hex, outcome=outcome, cost_micros=args.cost_micros)
        if args.blind_output:
            try:
                with args.blind_output.open("x", encoding="utf-8") as stream:
                    print(json.dumps(blind), file=stream)
            except OSError as exc:
                report["export_error"] = str(exc)
    return report
