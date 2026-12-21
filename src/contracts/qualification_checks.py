"""Reproduce the two faults and check each adapter's specific observation boundary."""
from importlib import import_module
from uuid import uuid4

from . import checkpoints, protocol
from .compare import SEEDS, _reproduced
from .evidence import fingerprint
from .reserve import assess, environment, run_sample
from .runners import GROUPS

METHOD = "boundary/v1"


class BoundaryMismatch(ValueError):
    """The observation is complete and contradicts a required value."""


def expected(language):
    group = next(group for group in ("dynamic", "managed", "native") if language in GROUPS[group])
    return import_module(f".boundary_{group}", __package__).expected()[language]


def check_boundary(packet, run, lang):
    if not isinstance(packet, dict):
        raise ValueError("missing boundary observation")
    protocol.validate_packet(packet, "observe", run, trace=1, step=1, call="1:1", complete=True)
    wanted, value = expected(lang), packet.get("value")
    if not isinstance(value, dict) or set(value) != set(wanted):
        raise ValueError("incomplete or unexpected boundary fields")
    for key in ("completed", "barrier"):
        if key in wanted and value[key] is not True:
            raise ValueError(f"unconfirmed boundary {key}")
    fields = []
    for key, target in wanted.items():
        actual = value[key]
        if isinstance(target, dict):
            if not isinstance(actual, dict) or set(actual) != set(target):
                raise ValueError(f"incomplete boundary {key}")
            fields.extend((f"{key}.{name}", item, actual[name]) for name, item in target.items())
        else:
            fields.append((key, target, actual))
    for name, target, actual in fields:
        if type(actual) is not type(target):
            raise ValueError(f"invalid boundary type at {name}")
    if lang == "php":
        for key, sample in value.items():
            calls = sample["calls"]
            if (calls < 0 or len(sample["types"]) != calls or len(sample["events"]) != calls
                    or not all(isinstance(t, str) for t in sample["types"])):
                raise ValueError(f"incomplete sender observations at {key}")
    for name, target, actual in fields:
        if fingerprint(target) != fingerprint(actual):
            raise BoundaryMismatch(f"boundary 1:1 {name}: expected {target!r}, observed {repr(actual)[:200]}")


def boundary(source):
    run, traces = uuid4().hex, [[{}]]
    packet = reason = None
    status = "satisfied"
    try:
        raw, failure = protocol.execute(source, run, METHOD, traces, environment=environment())
        if failure:
            raise ValueError(failure)
        [(_, _, _, packet)] = protocol.observations(raw, run, source.language, traces)
        check_boundary(packet, run, source.language)
    except BoundaryMismatch as error:
        status, reason = "violated", str(error)
    except (OSError, ValueError, RecursionError) as error:
        status, reason = "unknown", str(error)
    return dict(method=METHOD, observer=source.language, sha256=source.digest, run=run,
                status=status, observation=packet, reason=reason)


def replay(source, original, reference, plan, point):
    variant = original["variant"]
    seed = SEEDS[variant]
    result = run_sample(source, variant, reference, plan, [seed["steps"]])
    failure = original["first_failure"] or {}
    result["checkpoint"] = checkpoints.summary(point, result["records"])
    result["credited"] = (original["status"] == "violated"
                          and result["checkpoint"]["status"] == "satisfied"
                          and all(failure.get(k) == v for k, v in seed.items())
                          and _reproduced(original, result))
    return result


def check_replay(record, original, inputs, reference, plan, lang, variant, point):
    """The replay has its own run and trace=1, independent of the corpus ordinal."""
    steps = SEEDS[variant]["steps"]
    packets = {}
    for step, row in enumerate(record["records"], 1):
        packet = row["observation"]
        if not isinstance(packet, dict):
            raise ValueError("missing replay observation")
        packets[1, step] = protocol.validate_packet(packet, "observe", record["run"], trace=1,
                                                     step=step, call=f"1:{step}", complete=True)
        if packet.get("events_before") != ([] if step == 1 else ["A"]):
            raise ValueError("incorrect replay journal snapshot")
    # These are precisely the two known prefixes. The corpus independently
    # pins the ID, cause and raw mismatch for each of them.
    checked = assess(reference, plan, [steps], packets, None)
    checked["checkpoint"] = checkpoints.summary(point, checked["records"])
    if checked["checkpoint"]["status"] != "satisfied":
        raise ValueError(checked["checkpoint"]["reason"])
    if not _reproduced(original, checked):
        raise ValueError("defect did not reproduce")
    checked.update(variant=variant, observer=lang, run=record["run"], execution_error=None, reference=inputs["reference"],
                   sha256=inputs["programs"][lang]["source"], credited=True)
    if fingerprint(checked) != fingerprint(record):
        raise ValueError("invalid replay or mismatch with recorded observations")
