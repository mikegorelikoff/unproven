"""Local schedule experiment and offline reconstruction for the trusted reserve handler."""
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from . import outbox, protocol, sqlite_runs
from .accept_plan import _read
from .evidence import fingerprint
from .outbox_model import model, point_line, rule_changes
from .race_checks import EVIDENCE, METHOD, SCHEDULES, SCOPE, check_plan, outcome, require, same

STORY = "src/contracts/specs/story-race.md"
STORY_FILE = Path(__file__).with_name("specs") / "story-race.md"


def _inputs(args):
    source, worker, inputs = outbox._inputs(args)
    files = {"reserve.py": source.data, "outbox_worker.py": worker}
    for name in ("outbox_db.py", "race_worker.py"):
        files[name] = Path(__file__).with_name(name).read_bytes()
    inputs.update(delay_ms=args.delay_ms, schedules=list(SCHEDULES), method=METHOD,
                  requirements=dict(story=STORY, sha256=sha256(STORY_FILE.read_bytes()).hexdigest(),
                                    ids=["E04-REQ-04", "E04-REQ-05", "E04-REQ-06"]),
                  driver=sha256(files["race_worker.py"]).hexdigest())
    return source, files, inputs


def _plan(schedule, inputs):
    return dict(schedule=schedule, scope=SCOPE, method=EVIDENCE, revision=fingerprint(inputs),
                run=uuid4().hex, trace=uuid4().hex, variant=inputs["variant"],
                delay_ms=inputs["delay_ms"], deny_read=inputs["deny_read"],
                calls=[dict(step=i, key="A", units=1, call=uuid4().hex, tx=uuid4().hex) for i in (1, 2)])


def _report(source, inputs, records):
    revision = fingerprint(inputs)
    changed = rule_changes(source)
    point = point_line(source)
    used = set()
    runs = []
    require(len(records) == len(SCHEDULES), "expected two overlaps and one sequential control")
    for record, schedule in zip(records, SCHEDULES):
        check_plan(record["plan"], schedule, inputs, revision, used)
        result = outcome(record, point, changed)
        runs.append(dict(record=record, result=result))
    first, second, control = (r["result"] for r in runs)
    complete = (all(r["status"] == "satisfied" and r["overlap"]["status"] == "satisfied"
                    for r in (first, second)) and control["status"] == "satisfied"
                and control["overlap"]["status"] == "unknown")
    failed = any(r["result"]["status"] == "violated" for r in runs)
    status = "satisfied" if complete else ("violated" if failed else "unknown")
    return dict(status=status, method=METHOD, inputs=inputs, revision=revision, changed_rules=changed,
                static=dict(status="unknown", reason="no static concurrency model",
                            sequential_handler=model(source, changed)),
                code_checked=False, runs=runs, score=dict(matched=int(complete), total=1),
                ci_eligible=False, owner_decision=dict(status="pending"),
                delivery=dict(status="unknown", reason="no consumer observed"))


def _uncredited(reason, status="unknown", **detail):
    return dict(status=status, method=METHOD, reason=reason, score=dict(matched=0, total=1),
                code_checked=False, ci_eligible=False, **detail)


def _audit(path, source, inputs):
    try:
        report = protocol.decode(_read(path), report=True)
        require(report["method"] == METHOD, "wrong method")
        if report["status"] == "stale" or not same(report["inputs"], inputs):
            old = report["inputs"]
            changed = sorted(k for k in inputs if not same(old.get(k), inputs[k]))
            return _uncredited("stale schedule evidence", "stale", changed=changed)
        require(report["revision"] == fingerprint(inputs), "invalid report revision")
        records = [run["record"] for run in report["runs"]]
        for record in records:
            if record["plan"]["revision"] != report["revision"]:
                return _uncredited("mixed run revisions", "stale")
        recomputed = _report(source, inputs, records)
        if not same(report, dict(recomputed, local=True, command="race")):
            return _uncredited("stored results differ from observations", runs=recomputed["runs"])
        return dict(recomputed, audited=True)
    except (KeyError, TypeError, AttributeError, ValueError, RecursionError) as error:
        return _uncredited("cannot verify schedule: " + str(error))


def race(args):
    args.variant = args.variant or "control"
    args.delay_ms = args.delay_ms or 0
    if not 0 <= args.delay_ms <= 1000:
        raise ValueError("--delay-ms must be between 0 and 1000")
    try:
        source, files, inputs = _inputs(args)
    except (OSError, ValueError, RecursionError) as error:
        if args.check:
            return _uncredited(f"cannot revalidate schedule inputs: {error}", "stale")
        raise
    if args.check:
        result = _audit(args.check, source, inputs)
    else:
        args.store.mkdir(mode=0o700)
        records = [sqlite_runs.execute(_plan(schedule, inputs), files,
                                       args.store.resolve() / f"{index}-{schedule}.sqlite3", "race_worker.py")
                   for index, schedule in enumerate(SCHEDULES, 1)]
        result = _report(source, inputs, records)
    try:
        current = _inputs(args)[2]
        drift = sorted(k for k in inputs if not same(current[k], inputs[k]))
    except (OSError, ValueError, RecursionError) as error:
        drift = [f"cannot recheck schedule inputs: {error}"]
    if drift:
        result.update(_uncredited("inputs changed during observation", "stale", changed=drift))
    return result
