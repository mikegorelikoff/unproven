"""Local cancellation training rule. Auditing a report never replays a request."""
from hashlib import sha256
from pathlib import Path
import re
from uuid import uuid4

from . import outbox, protocol, sqlite_runs
from .accept_plan import _read
from .cancel_checks import RULE, outcome
from .evidence import fingerprint
from .outbox_model import model, point_line, rule_changes
from .race_checks import require, same

METHOD = "sqlite-cancel"
STORY = "src/contracts/specs/story-cancel.md"
STORY_FILE = Path(__file__).with_name("specs") / "story-cancel.md"
IDS = ("run", "trace", "call", "tx")


def _inputs(args):
    source, worker, inputs = outbox._inputs(args)
    files = {"reserve.py": source.data, "outbox_worker.py": worker}
    for name in ("outbox_db.py", "cancel_worker.py"):
        files[name] = Path(__file__).with_name(name).read_bytes()
    schedules = ["lost"] if args.variant == "lost-ack" else ["before", "after"]
    inputs.update(method=METHOD, rule=RULE, schedules=schedules,
                  requirements=dict(story=STORY, sha256=sha256(STORY_FILE.read_bytes()).hexdigest(),
                                    ids=["E04-REQ-07", "E04-REQ-08", "E04-REQ-09"]),
                  driver=sha256(files["cancel_worker.py"]).hexdigest())
    return source, files, inputs


def _plan(inputs, schedule, ids):
    return dict(ids, method="bounded-samples", scope="reserve/v1 A1", key="A", units=1, step=1,
                revision=fingerprint(inputs), schedule=schedule, variant=inputs["variant"],
                deny_read=inputs["deny_read"])


def _report(source, inputs, records):
    changed, point = rule_changes(source), point_line(source)
    runs, used = [], set()
    require(len(records) == len(inputs["schedules"]), "wrong number of attempts")
    for record, schedule in zip(records, inputs["schedules"]):
        plan = record["plan"]
        ids = {k: plan[k] for k in IDS}
        for value in ids.values():
            require(isinstance(value, str) and re.fullmatch("[0-9a-f]{32}", value)
                    and value not in used, "missing or repeated identifier")
            used.add(value)
        require(same(plan, _plan(inputs, schedule, ids)), "wrong cancellation plan")
        result = outcome(record, point, changed)
        runs.append(dict(record=record, result=result))
    statuses = {r["result"]["status"] for r in runs}
    status = "violated" if "violated" in statuses else "unknown" if "unknown" in statuses else "satisfied"
    return dict(status=status, inputs=inputs, revision=fingerprint(inputs), journal=fingerprint(records),
                changed_rules=changed, attempts=len(records), automatic_retries=0, runs=runs,
                static=dict(status="unknown", reason="no static cancellation model",
                            sequential_handler=model(source, changed)))


def _audit(path, source, inputs, scope):
    try:
        prior = protocol.decode(_read(path), report=True)
        require(prior["method"] == METHOD, "wrong method")
        if prior["status"] == "stale" or not same(prior["inputs"], inputs):
            changed = sorted(k for k in inputs if not same(prior["inputs"].get(k), inputs[k]))
            return dict(status="stale", reason="cancellation inputs changed", changed=changed)
        require(prior["revision"] == fingerprint(inputs), "wrong input revision")
        require(isinstance(prior["runs"], list), "missing runs")
        records = [run["record"] for run in prior["runs"]]
        if any(record["plan"]["revision"] != prior["revision"] for record in records):
            return dict(status="stale", reason="mixed run revisions")
        recomputed = _report(source, inputs, records)
        if not same(prior, dict(scope, **recomputed, command="cancel", local=True)):
            return dict(status="unknown", reason="stored report differs from observations",
                        runs=recomputed["runs"])
        return dict(recomputed, audited=True)
    except (KeyError, TypeError, AttributeError, ValueError, RecursionError) as error:
        return dict(status="unknown", reason="cannot verify cancellation: " + str(error))


def cancel(args):
    args.variant = args.variant or "control"
    scope = dict(method=METHOD, rule=RULE, code_checked=False, ci_eligible=False,
                 owner_decision=dict(status="pending"),
                 delivery=dict(status="unknown", reason="no consumer observed"))
    try:
        source, files, inputs = _inputs(args)
    except (OSError, ValueError, RecursionError) as error:
        if args.check:
            return dict(scope, status="stale", reason=f"cannot revalidate cancellation inputs: {error}")
        raise
    if args.check:
        result = _audit(args.check, source, inputs, scope)
    else:
        args.store.mkdir(mode=0o700)
        records = []
        for schedule in inputs["schedules"]:
            plan = _plan(inputs, schedule, {k: uuid4().hex for k in IDS})
            database = args.store.resolve() / f"{schedule}.sqlite3"
            records.append(sqlite_runs.execute(plan, files, database, "cancel_worker.py"))
        result = _report(source, inputs, records)
    try:
        current = _inputs(args)[2]
        drift = sorted(k for k in inputs if not same(current[k], inputs[k]))
    except (OSError, ValueError, RecursionError) as error:
        drift = [f"cannot recheck cancellation inputs: {error}"]
    if drift:
        return dict(scope, status="stale", reason="inputs changed during observation", changed=drift)
    return dict(scope, **result)
