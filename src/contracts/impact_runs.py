"""Two fresh executions of the changed examples, or audit their recorded packets."""
from uuid import uuid4

from . import protocol
from .evidence import fingerprint
from .expand import ACTIONS_BY_NAME
from .reserve import _discard_repeated, environment

CASES = ("A4,A1", "A4,A4", "A1,A1", "A1,A2")
TRACES = [[ACTIONS_BY_NAME[name] for name in case.split(",")] for case in CASES]
METHOD = "bounded-samples"


def _facts(row):
    facts = {}
    for prefix, state in (("old", row["before"]), ("new", row["after"])):
        facts[prefix + ".Stock"] = state["stock"]
        facts[prefix + ".Units"] = state["accepted"].get("A", 0)
        facts[prefix + ".Other"] = state["accepted"].get("B", 0)
        if "rejected" in state:
            facts[prefix + ".Rejected"] = state["rejected"].get("A", 0)
    return facts


def _step(packet, row, journal):
    if row["status"] != "valid":
        return dict(status="unknown", reason=row["reason"])
    wanted = dict(reply=row["reply"], facts=_facts(row), events_before=journal,
                  events=journal + row["delta"], delta=row["delta"], points={})
    if (not isinstance(packet.get("reply"), str) or not isinstance(packet.get("facts"), dict)
            or set(packet["facts"]) != set(wanted["facts"])
            or any(type(v) is not int for v in packet["facts"].values())
            or packet.get("points") != {}):
        return dict(status="unknown", reason="missing or invalid reply or state")
    for field in ("events_before", "events", "delta"):
        if not isinstance(packet.get(field), list) or not all(isinstance(v, str) for v in packet[field]):
            return dict(status="unknown", reason="missing or invalid journal")
    if packet["events"] != packet["events_before"] + packet["delta"]:
        return dict(status="unknown", reason="inconsistent journal")
    if (packet["events_before"] != journal or any(packet["facts"][k] != v
            for k, v in wanted["facts"].items() if k.startswith("old."))):
        return dict(status="unknown", reason="planned starting state not observed")
    for key, value in wanted.items():
        if fingerprint(packet[key]) != fingerprint(value):
            return dict(status="violated", field=key, expected=value, observed=packet[key])
    return dict(status="satisfied")


def records(run, language, examples):
    packets = {}
    failure = run["error"]
    try:
        for trace, step, _, packet in protocol.observations(run["wire"].encode(), run["run"], language, TRACES):
            packets[trace, step] = packet
    except (ValueError, RecursionError) as error:
        failure = failure or f"incomplete execution: {error}"
        _discard_repeated(run["wire"].encode(), run["run"], packets)
    result = {}
    for trace, case in enumerate(CASES, 1):
        steps, journal = [], []
        for step, row in enumerate(examples[case], 1):
            packet = packets.get((trace, step))
            if steps and steps[-1]["status"] != "satisfied":
                check = dict(status="unknown", reason="previous transition not established")
            elif packet is None:
                check = dict(status="unknown", reason=failure or "missing observation")
            else:
                check = _step(packet, row, journal)
            steps.append(dict(check, rule=row.get("rule"), step=step))
            if row["status"] == "valid":
                journal += row["delta"]
        statuses = {s["status"] for s in steps}
        status = "violated" if "violated" in statuses else "unknown" if "unknown" in statuses else "satisfied"
        result[case] = dict(status=status, steps=steps, method=METHOD, scope=case,
                            language=language, run=run["run"], revision=run["revision"])
    return result, failure


def execute(program, revision, examples):
    run = dict(run=uuid4().hex, revision=revision, error=None, wire="")
    try:
        raw, run["error"] = protocol.execute(program, run["run"], "control", TRACES, environment=environment())
        run["wire"] = raw.decode()
    except UnicodeDecodeError as error:
        run["wire"] = error.object[:error.start].decode()
        run["error"] = run["error"] or "invalid UTF-8 observation"
    except (ValueError, OSError) as exc:
        run["error"] = f"incomplete execution: {exc}"
    run["records"], run["error"] = records(run, program.language, examples)
    return run


def score(runs, revision, manifest, *, stale=False, unavailable=None):
    """Only credit current measurements. Keep partial counterexamples visible."""
    language = manifest["language"]
    pairs = {case: dict(scope=case, method=METHOD, outcomes=[], errors=[])
             for case in manifest["planned_cases"]}
    seen = set()
    outcomes = set()
    for pos in range(2):
        label = f"run {pos + 1}"
        try:
            if not isinstance(runs, list) or len(runs) != 2:
                raise ValueError("two independent executions required")
            run = runs[pos]
            if not isinstance(run, dict):
                raise ValueError("missing run")
            if stale or run.get("revision") != revision:
                stale = True
                raise ValueError("different revision")
            if not isinstance(run["run"], str) or not run["run"] or run["run"] in seen:
                raise ValueError("missing or reused execution")
            seen.add(run["run"])
            if run["error"] is not None and (not isinstance(run["error"], str) or not run["error"]):
                raise ValueError("invalid execution error")
            if not isinstance(run["wire"], str) or len(run["wire"].encode()) > protocol.OUTPUT_LIMIT:
                raise ValueError("invalid wire data")
            if not isinstance(run["records"], dict) or run["records"].keys() - set(CASES):
                raise ValueError("unexpected records")
            measured, failure = records(run, language, manifest["examples"])
        except (ValueError, KeyError, TypeError, RecursionError) as error:
            outcomes.add("unknown")
            for pair in pairs.values():
                pair["outcomes"].append(None)
                pair["errors"].append(f"{label}: {error}")
            continue
        for case, pair in pairs.items():
            row = measured.get(case)
            pair["outcomes"].append(row["status"] if row else None)
            if not row or fingerprint(row) != fingerprint(run["records"].get(case)):
                pair["errors"].append(f"{label}: missing or inconsistent record")
                outcomes.add("unknown")
            elif row["status"] != "satisfied":
                pair["errors"].append(f"{label}: {row['status']}")
                outcomes.add(row["status"])
            if failure:
                pair["errors"].append(f"{label}: unconfirmed execution: {failure}")
                outcomes.add("unknown")
    if unavailable:
        outcomes.add("unknown")
        for pair in pairs.values():
            pair["errors"].append(unavailable)
    status = "stale" if stale else "unknown" if "unknown" in outcomes else "violated" if outcomes else "satisfied"
    return dict(language=language, method=METHOD, matched=sum(not p["errors"] for p in pairs.values()),
                status=status, total=len(pairs), pairs=pairs)
