"""Lossless value probes. These requests never enter the reserve action domain."""
import re
from uuid import uuid4

from . import protocol
from .predicate import MAX_INT
from .reserve import environment

METHOD = "profile/v1"
SCOPE = "one value per process"
PROBES = (
    dict(integer=MAX_INT, wide="9007199254740992"),
    dict(integer=-MAX_INT, wide="1", optional=None),
    dict(integer=0, wide="-9007199254740993", optional=""),
)


def validate(value):
    if not isinstance(value, dict) or set(value) - {"integer", "wide", "optional"}:
        raise ValueError("expected an object with integer, wide and optional")
    if type(value.get("integer")) is not int or abs(value["integer"]) > MAX_INT:
        raise ValueError("missing or unsafe integer")
    wide = value.get("wide")
    if not isinstance(wide, str) or not re.fullmatch(r"0|-?[1-9][0-9]*", wide):
        raise ValueError("wide must be a canonical decimal string")
    optional = value.get("optional")
    if optional is not None:
        if not isinstance(optional, str):
            raise ValueError("optional must be text or null")
        optional.encode("utf-8")  # JSON escapes can encode an unpaired surrogate.


def check_response(packet, run, value):
    if not isinstance(packet, dict):
        raise ValueError("missing profile observation")
    protocol.validate_packet(packet, "observe", run, trace=1, step=1, call="1:1", complete=True)
    observed = packet.get("value")
    validate(observed)
    for key in ("integer", "wide", "optional"):
        if (key in value) != (key in observed) or value.get(key) != observed.get(key):
            raise ValueError(f"{key} changed value or presence")


def _probe(source, value):
    run = uuid4().hex
    traces = [[value]]
    packet = reason = None
    try:
        raw, failure = protocol.execute(source, run, METHOD, traces, environment=environment())
        if failure:
            raise ValueError(failure)
        # Consume close and reject extra output before accepting the observation.
        [(_, _, _, packet)] = protocol.observations(raw, run, source.language, traces)
        check_response(packet, run, value)
    except (OSError, ValueError, RecursionError) as error:
        reason = str(error)
    return dict(run=run, observer=source.language, sha256=source.digest, observation=packet,
                status="unknown" if reason else "satisfied", reason=reason)


def probe(sources, value):
    validate(value)
    results = {lang: _probe(source, value) for lang, source in sources.items()}
    reason = next((r["reason"] for r in results.values() if r["reason"]), None)
    calls = sum(r["observation"] is not None for r in results.values())
    return dict(method=METHOD, protocol=1, scope=SCOPE, input=value, results=results,
                attempts=len(results), calls=calls, status="unknown" if reason else "satisfied", reason=reason)
