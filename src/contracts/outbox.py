"""Run a trusted local reserve handler twice, with a separate observer after each call."""
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from tokenize import detect_encoding
from uuid import uuid4

from . import outbox_db, protocol
from .accept_plan import _read
from .evidence import fingerprint, identity, runtime_identity
from .expand import source_revisions
from .impact_graph import module_digest, rule_inputs
from .outbox_checks import evaluate, localization, summarize
from .outbox_model import RULES, model, point_line, rule_changes
from .source import parse_source

METHOD = "sqlite-outbox"
WORKER = Path(__file__).with_name("outbox_worker.py")


def _inputs(args):
    raw = _read(args.service)
    source = parse_source(args.service, data=raw)
    contract = source.single()
    source.require_unique_entry(contract)
    if source.language != "python" or (contract.id, contract.function) != ("reserve/v1", "reserve"):
        raise ValueError("expected Python reserve/v1 on reserve")
    try:
        if detect_encoding(BytesIO(raw).readline)[0] != "utf-8":
            raise ValueError("expected UTF-8 service source")
    except SyntaxError as error:
        raise ValueError(str(error)) from error
    worker = WORKER.read_bytes()
    inputs = dict(source=source.digest, implementation=source_revisions(source)[1]["implementation"],
                  rules=rule_inputs(source), reference=fingerprint(RULES),
                  observer=module_digest("outbox_db", "outbox_checks"),
                  worker=sha256(worker).hexdigest(), verifier=identity(source, method=METHOD),
                  runtime=runtime_identity("python"), sqlite=sqlite3.sqlite_version,
                  schema=fingerprint(outbox_db.SCHEMA), variant=args.variant, deny_read=args.deny_read)
    return source, worker, inputs


def _previous(path, inputs):
    if not path:
        return None
    prior = protocol.decode(_read(path), report=True)
    old = prior.get("inputs")
    if (prior.get("method") != METHOD or not isinstance(old, dict)
            or old.keys() != inputs.keys() or prior.get("revision") != fingerprint(old)):
        raise ValueError("expected outbox report with intact input revision")
    changed = sorted(k for k in old if fingerprint(old[k]) != fingerprint(inputs[k]))
    if "rules" in changed and "source" not in changed and "verifier" in changed:
        changed.remove("rules")
    return dict(status="stale" if changed or prior.get("drift") else "unchanged",
                changed=changed, reused=False)


def _observe(adapter, request, variant):
    run = request["run"]
    raw, error = protocol.execute(adapter, run, variant, [[request]], environment={})
    if error:
        return None, error
    lines = raw.splitlines()
    if len(lines) not in (2, 3):
        raise ValueError("missing or ambiguous call packets")
    common = {k: request[k] for k in ("trace", "step", "key", "tx", "call")}
    protocol.validate_packet(protocol.decode(lines[0]), "capabilities", run,
                             **common, version=1, observer="sqlite")
    item = protocol.validate_packet(protocol.decode(lines[1]), "observe", run, **common)
    if ("reply" not in item or not isinstance(item.get("visits"), list)
            or not all(isinstance(v, dict) and all(type(v.get(k)) is int and v[k] >= 0
                       for k in ("line", "debits", "rows")) for v in item["visits"])):
        raise ValueError("invalid reply or checkpoint packet")
    if len(lines) != 3 or item.get("barrier") != ("rolled-back" if variant == "rollback" else "committed"):
        return item, "missing or inconsistent completion barrier"
    protocol.validate_packet(protocol.decode(lines[2]), "close", run, **common, ok=True)
    return item, None


def _execute(source, worker, database, args):
    run, trace = uuid4().hex, uuid4().hex
    calls = [dict(run=run, trace=trace, step=i, call=uuid4().hex, tx=uuid4().hex,
                  key="A", units=1) for i in (1, 2)]
    try:
        outbox_db.initialize(database, run)
    except sqlite3.Error as error:
        raise ValueError(f"cannot initialize isolated database: {error}") from error
    initial = outbox_db.read(database)
    ready = initial == dict(inventory=dict(rows=[dict(run=run, stock=3)]),
                            debits=dict(rows=[]), outbox=dict(rows=[]))
    stopped = None if ready else "unconfirmed initial state"
    steps = []
    with TemporaryDirectory(prefix="outbox-") as directory:
        driver, service = (Path(directory) / name for name in ("worker.py", "reserve.py"))
        driver.write_bytes(worker)
        service.write_bytes(source.data)
        adapter = protocol.Adapter("python", source.digest,
                                   (sys.executable, "-I", "-B", "-S", str(driver),
                                    str(service), str(database)), timeout=5)
        for request in calls:
            observation, failure, snapshot = None, stopped, None
            if not stopped:
                try:
                    if driver.read_bytes() != worker or service.read_bytes() != source.data:
                        raise ValueError("changed working copy")
                    observation, failure = _observe(adapter, request, args.variant)
                except (OSError, ValueError, RecursionError) as error:
                    failure = str(error)
                if failure:
                    stopped = "previous call has no confirmed barrier"
                else:
                    snapshot = outbox_db.read(database, args.deny_read)
            before = steps[-1]["snapshot"] if steps else initial
            steps.append(evaluate(request, calls[0], point_line(source), observation, before, snapshot, failure))
    return dict(run=run, trace=trace, initial=initial, steps=steps)


def outbox(args):
    args.variant = args.variant or "control"
    source, worker, inputs = _inputs(args)
    previous = _previous(args.previous, inputs)
    changed = rule_changes(source)
    translation = model(source, changed)
    args.store.mkdir(mode=0o700)
    result = _execute(source, worker, args.store.resolve() / "outbox.sqlite3", args)
    score = localization(result["steps"], args.variant, not changed)
    if score["located"]:
        # A match must survive the same two calls with a fresh run and a clean database.
        with TemporaryDirectory(prefix="outbox-replay-") as directory:
            replay = _execute(source, worker, Path(directory).resolve() / "outbox.sqlite3", args)
        score = localization(replay["steps"], args.variant, replay["run"] != result["run"])
    try:
        current = _inputs(args)[2]
        drift = sorted(k for k in inputs if current[k] != inputs[k])
    except (OSError, ValueError, RecursionError) as error:
        drift = [f"cannot recheck inputs: {error}"]
    if drift:
        score["located"] = 0
    status = summarize(result["steps"], changed)
    stale = bool(drift or previous and previous["status"] == "stale")
    return dict(result, method=METHOD, inputs=inputs, revision=fingerprint(inputs),
                previous=previous, drift=drift, changed_rules=changed,
                status="stale" if stale else status, current_status="stale" if drift else status,
                static=translation, evidence="bounded-samples", code_checked=False,
                localization=score,
                delivery=dict(status="unknown", reason="no consumer observed"),
                owner_decision=dict(status="pending"), ci_eligible=False,
                acceptance="requires independent full CI run")
