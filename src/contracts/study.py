"""Closed local paired exercise. No user-provided executable or model backend."""
from argparse import Namespace
from hashlib import sha256
import json
from pathlib import Path
from random import SystemRandom
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic_ns
from uuid import uuid4

from .accept import accept
from .accept_plan import BASELINE, _files, _read, snapshot
from .corpus import FIXTURES, _fixtures
from .evidence import fingerprint, runtime_identity
from .race import STORY_FILE as RACE_STORY
from .protocol import decode
from .race_checks import require

ARMS = ("baseline", "contracts")
TASK = "After a shortage a new quantity on the same key must conflict. Preserve service effects."
INTERVAL = "paired-bootstrap-percentile-95"
WORKER = Path(__file__).with_name("study_worker.py")
STORY = WORKER.with_name("specs") / "story-pair.md"
SCOPE = dict(synthetic=True, paid_calls=0, ci_eligible=False, code_checked=False,
             owner_decision={"status": "pending"}, okr_measured=False)
FIXED = dict(protocol="local-pairs/v1", task="reserve/change-shortage", model="scripted/v1",
             tools=[], permissions=["structured-edit"], method="bounded-samples",
             interval=INTERVAL, hidden=["rule-change", "retry", "overlap", "cancel"])
COSTS = dict(preparation=2, execution=4, review=3, maintenance=1)


def _keys(data, expected):
    require(type(data) is dict, "expected protocol object")
    missing = set(expected) - data.keys()
    require(not missing, "missing " + ", ".join(sorted(missing)))
    require(set(data) == set(expected), "unexpected protocol field")


def validate(plan):
    _keys(plan, [*FIXED, "pairs", "series", "threshold_pp", "limits", "costs"])
    for key, value in FIXED.items():
        require(plan[key] == value, "unsupported " + key)
    require(type(plan["threshold_pp"]) is int and 1 <= plan["threshold_pp"] <= 100, "invalid threshold_pp")
    sizes = {"control": 20, "interruptions": 3, "cost-control": 20}
    require(type(plan["series"]) is str and plan["series"] in sizes, "unknown series")
    require(type(plan["pairs"]) is int and plan["pairs"] == sizes[plan["series"]], "invalid pairs")
    _keys(plan["costs"], COSTS)
    require(fingerprint(plan["costs"]) == fingerprint(COSTS), "invalid costs")
    limits = plan["limits"]
    _keys(limits, ("session_units", "series_units", "turns", "tool_calls", "seconds", "paid_calls"))
    require(all(type(v) is int for v in limits.values()), "invalid limits")
    require(limits["turns"] == 1 and limits["tool_calls"] == limits["paid_calls"] == 0,
            "only one scripted turn without tools or paid calls")
    require(1 <= limits["seconds"] <= 30, "invalid seconds")
    require(limits["session_units"] >= sum(COSTS.values()), "insufficient session_units")
    require(limits["series_units"] >= 2 * plan["pairs"] * sum(COSTS.values()), "insufficient series_units")


def revision(examples, plan):
    _fixtures(examples)
    protected = examples / "acceptance"
    _, baseline = _files(protected)
    require(baseline == BASELINE, "changed protected baseline")
    code = {p.name: sha256(p.read_bytes()).hexdigest() for p in WORKER.parent.glob("*.py")}
    repair = STORY.parent
    stories = (STORY, STORY.with_name("story-decision.md"), RACE_STORY, RACE_STORY.with_name("story-cancel.md"),
               RACE_STORY.with_name("story-outbox.md"), repair / "story-acceptance.md", repair / "story-change.md")
    with TemporaryDirectory() as directory:
        build = Path(directory)
        for name in BASELINE:
            (build / name).write_bytes(_read(protected / name))
        e02 = fingerprint(snapshot(protected / "plan.json", build).versions)
    return dict(e02=e02, sqlite=sqlite3.sqlite_version,
                requirements={p.name: sha256(p.read_bytes()).hexdigest() for p in stories},
                runtimes={lang: runtime_identity(lang) for lang in ("python", "typescript")},
                plan=fingerprint(plan), verifier=fingerprint(code), fixtures=fingerprint(FIXTURES),
                acceptance=sha256(_read(protected / "plan.json")).hexdigest(), baseline=fingerprint(baseline))


def baseline(examples):
    with TemporaryDirectory() as directory:
        build = Path(directory)
        for name in BASELINE:
            (build / name).write_bytes(_read(examples / "acceptance" / name))
        result = accept(Namespace(plan=examples / "acceptance/plan.json", build=build, timeout=False,
                                  check=None, blind_output=None, cost_micros=0))
    require(result["experiment_passed"] and result["blind"]["outcome"] == "passed",
            "incomplete E02 baseline")
    return dict(blind=result["blind"], revision=fingerprint(result["inputs"]), method=result["method"])


def response(series, index, arm):
    # Preassigned edits exercise discordant pairs in both directions. No score here.
    if series == "interruptions":
        return ("error", "skipped", "timeout")[index] if arm == "contracts" else "conflict"
    if series == "cost-control":
        if index < 10:
            return "reserved"
        return "conflict" if arm == "contracts" else "duplicate-event"
    edits = ("reserved", "duplicate-event", "stale-read", "ignore-before")
    if index < 10 or (10 <= index < 14 and arm == "contracts") or (14 <= index < 16 and arm == "baseline"):
        return "conflict"
    return edits[index % len(edits)]


def valid_solution(value):
    return (isinstance(value, dict) and set(value) == {"reply", "service", "claimed_ready"}
            and value["reply"] in ("conflict", "reserved")
            and value["service"] in ("control", "duplicate-event", "stale-read", "ignore-before")
            and type(value["claimed_ready"]) is bool)


def session(plan, task, source, edit):
    if edit == "skipped":
        return "skipped", None
    with TemporaryDirectory() as directory:
        try:
            result = subprocess.run([sys.executable, "-I", "-B", "-S", str(WORKER.resolve())],
                                    cwd=directory, env={}, capture_output=True, check=True,
                                    input=json.dumps(dict(task=task, source=source, response=edit)).encode(),
                                    timeout=plan["limits"]["seconds"])
            record = decode(result.stdout)
            _keys(record, ("outcome", "solution"))
            outcome, solution = record["outcome"], record["solution"]
            if ((outcome == "submitted" and valid_solution(solution))
                    or (outcome in ("error", "timeout") and solution is None)):
                return outcome, solution
            return "error", None
        except subprocess.TimeoutExpired:
            return "timeout", None
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            return "error", None


def charges(outcome, series="control", reserved=False):
    if series == "cost-control" and outcome == "submitted" and reserved:
        # Prespecified synthetic allocation for the 40 + 90 + 50 + 20 exercise.
        return dict(COSTS, execution=5, review=2)
    # Fixed training tariff in abstract units, including review of failed assignments.
    return dict(COSTS, execution={"submitted": 4, "error": 2, "skipped": 0, "timeout": 3}[outcome])


def assign(plan, examples):
    rng = SystemRandom()
    raw = _read(examples / "change/reserve.py")
    require(sha256(raw).hexdigest() == FIXTURES["change/reserve.py"], "changed session input")
    code = raw.decode().replace('return "conflict"', 'return "TODO"', 1)
    plain = "".join(line for line in code.splitlines(keepends=True) if not line.startswith("# @"))
    blind, pairs = [], []
    for index in range(plan["pairs"]):
        order = []
        for arm in rng.sample(ARMS, 2):
            token = uuid4().hex
            source = code if arm == "contracts" else plain
            start = monotonic_ns()
            outcome, solution = session(plan, TASK, source, response(plan["series"], index, arm))
            costs = charges(outcome, plan["series"], solution is not None and solution["reply"] == "reserved")
            order.append(dict(id=token, arm=arm, costs=costs, outcome=outcome,
                              elapsed_ns=monotonic_ns()-start, prompt=fingerprint([TASK, source])))
            blind.append(dict(id=token, solution=solution))
        pairs.append(dict(pair=uuid4().hex, order=order))
    rng.shuffle(blind)
    return blind, pairs


def study(args):
    plan = decode(_read(args.plan))
    validate(plan)
    require(not args.store.exists() and not args.store.is_symlink(), "use a new study directory")
    initial = revision(args.examples, plan)
    e02 = baseline(args.examples)
    blind, pairs = assign(plan, args.examples)
    key = dict(plan=plan, revision=initial, baseline=e02, pairs=pairs)
    try:
        current = revision(args.examples, decode(_read(args.plan)))
    except (OSError, ValueError):
        current = None
    key["stale"] = initial != current or e02["revision"] != initial["e02"]
    records = dict(submissions=blind)
    digest = fingerprint(dict(blind=records, key=key))
    # No evaluator paths, prior answers or session files exist during the run.
    args.store.mkdir(mode=0o700)
    with TemporaryDirectory(dir=args.store) as directory:
        bundle = Path(directory) / "bundle"
        bundle.mkdir(mode=0o700)
        for name, value in (("blind", records), ("key", key)):
            (bundle / (name + ".json")).write_text(json.dumps(value, indent=2) + "\n")
        bundle.rename(args.store / "bundle")
    totals = {}
    for arm in ARMS:
        sessions = [s for p in pairs for s in p["order"] if s["arm"] == arm]
        totals[arm] = dict(assigned=len(sessions), unsuccessful=sum(s["outcome"] != "submitted" for s in sessions),
                           spent=sum(sum(s["costs"].values()) for s in sessions))
    return dict(SCOPE, status="stale" if key["stale"] else "valid",
                reason="study inputs changed" if key["stale"] else None,
                method="scripted-pairs", digest=digest, revision=initial,
                pairs=len(pairs), baseline=e02["blind"]["outcome"], groups=totals,
                blind="bundle/blind.json", private_key="bundle/key.json")
