"""Recheck one recorded violation on a trusted local revision of reserve/v1."""
from datetime import datetime, timezone
from hashlib import sha256

from .compare import ASSUMPTIONS, PROTOCOL, _previous, _program, _reproduced, _reproducer, program_changes
from .evidence import fingerprint
from .expand import expand
from .protocol import validate_packet
from .reserve import assess, environment, expectations, run_sample
from .samples import RESERVE
from .source import parse_source


def _model_version(model):
    # A byte-identical reference may have moved. Paths are diagnostic only.
    def content(rows):
        return [{k: v for k, v in row.items() if k != "file"} for row in rows]

    return fingerprint([model["inputs"], model["fingerprint"], model["profile"],
                        content(model["rules"]), content(model["table"])])


def _saved_traces(scope, records):
    if scope == "bounded-samples":
        return RESERVE.traces
    if scope == "saved-prefix":
        digest = fingerprint([r["action"] for r in records])
        for trace in RESERVE.traces:
            if fingerprint(trace) == digest:
                return [trace]
    raise ValueError("invalid comparison scope or trace")


def _original(old, language, variant, goal, reference, plan):
    """Rebuild the failures in corpus order. The global first may belong to another goal."""
    saved = old["results"][language].get(variant)
    if saved is None:
        raise ValueError("variant not found in comparison")
    inputs = old["inputs"]
    if (saved["observer"] != language or saved["variant"] != variant
            or saved["reference"] != reference["fingerprint"]
            or saved["sha256"] != inputs["programs"][language]["source"]
            or saved["sha256"] != inputs["files"][language]
            or not isinstance(saved["run"], str) or not saved["run"]):
        return None

    records = saved["records"]
    traces = _saved_traces(old["scope"], records)
    packets = {}
    for record in records:
        trace, step, packet = record["trace"], record["step"], record["observation"]
        if packet is not None:
            packets[trace, step] = validate_packet(packet, "observe", saved["run"], trace=trace,
                                                  step=step, call=f"{trace}:{step}", complete=True)
    checked = assess(reference, plan, traces, packets, saved["reason"])
    first = checked["first_failure"]
    prefix = first["steps"] if first else traces[0]
    checked["reproducer"] = _reproducer(old["fingerprint"], language, variant, prefix)
    # Canonical JSON distinguishes false/true from 0/1, including nested actions.
    if fingerprint(checked) != fingerprint({key: saved[key] for key in checked}):
        return None

    failure = min((f for f in checked["failures"] if f["id"] == goal),
                  key=lambda f: f["step"], default=None)
    if failure is None:
        raise ValueError("no recorded violation for this language, variant and goal")
    return dict(run=saved["run"], sha256=saved["sha256"], first_failure=failure,
                records=[r for r in records if r["trace"] == failure["trace"] and r["step"] <= failure["step"]])


def probe(args):
    old = _previous(args.report)
    if not isinstance(old.get("run"), str) or not old["run"].strip():
        raise ValueError("missing comparison run ID")
    language, variant, goal = args.language, args.variant, args.goal
    report = dict(method="reserve-probe", scope="saved-prefix", ci_eligible=False, code_checked=False,
                  timestamp=datetime.now(timezone.utc).isoformat(), assumptions=ASSUMPTIONS,
                  language=language, variant=variant, goal=goal, previous_run=old["run"])
    inputs = old["inputs"]
    raw = {name: getattr(args, name).read_bytes() for name in ("reference", "requirements")}
    try:
        if (inputs["protocol"] != PROTOCOL or inputs["assumptions"] != ASSUMPTIONS
                or any(sha256(data).hexdigest() != inputs["files"][key] for key, data in raw.items())):
            return dict(report, status="stale", reason="reference, requirements or protocol changed")
        reference = expand(parse_source(args.reference, data=raw["reference"]), args.requirements,
                           requirements_data=raw["requirements"])
        if (reference["fingerprint"] != inputs["reference"]
                or _model_version(old["reference"]) != _model_version(reference)):
            return dict(report, status="stale", reason="reference, verifier or table changed")
        plan = expectations(reference)
        original = _original(old, language, variant, goal, reference, plan)
        if original is None:
            return dict(report, status="stale", reason="saved observations, input or violation changed")

        source = parse_source(args.program)
        current = _program(source, language)
        prior = inputs["programs"][language]
        env = fingerprint(environment())
        changed = current != prior or inputs["environment"] != env
        previous = dict(status="stale" if changed else "unchanged", environment=inputs["environment"],
                        **program_changes(prior, current))
    except (KeyError, AttributeError, TypeError) as error:
        raise ValueError("incomplete or invalid comparison report") from error

    steps = original["first_failure"]["steps"]
    # Keep whole-table gaps separate. Missing transitions on this prefix still
    # carry their own reasons in the plan and yield unknown in assess().
    result = run_sample(source, variant, dict(reference, reason=None), plan, [steps])
    profile = reference["profile"]
    open_goals = [rule["id"] for rule in reference["rules"]
                  if rule["id"] != goal or result["status"] != "satisfied"]
    open_goals.extend(f'{profile["operation"]}/{item["id"]}' for item in reference["pending"])
    return dict(report, run=result["run"], status=result["status"], reason=result["reason"],
                environment=env, protocol=PROTOCOL, reference_status=reference["status"],
                reference_reason=reference["reason"],
                reference=reference["fingerprint"], owner_decision=reference["owner_decision"],
                initial=dict(profile["initial"], events=profile["events"]), steps=steps,
                previous=previous, program=current, original=original, result=result,
                reproduced=_reproduced(original, result), open_goals=open_goals)
