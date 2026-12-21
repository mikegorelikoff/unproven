"""Generate a closed, synthetic service exercise. Never export arbitrary program text."""
from argparse import Namespace
from hashlib import sha256
import json
from pathlib import Path
from random import SystemRandom
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from uuid import uuid4

from . import impact_runs, protocol
from .accept_plan import _read
from .cancel import cancel
from .evidence import fingerprint
from .impact import impact
from .outbox import outbox
from .race import race
from .race_checks import require

# Only these reviewed fixture bytes can be executed or projected into evaluator data.
FIXTURES = {
    "outbox/reserve.py": "4e944aaea2d6207d10a5714a04c7c952e087d20dea32f88cebd473d7a18358c7",
    "change/dependencies.json": "921119efc375988e908f4b3366651f3e6311ea8438f85c5d423f151d707fa426",
    "change/plan.json": "0dcb6c84b3bbfb06351177127c3ab587fc8771940adbc2f41bfabbf91d3ed558",
    "change/requirements.json": "5e8d8e186a8f25024b84b476159d75f35a522efee1ed48c82fffd27196558d44",
    "change/reserve.py": "411b85a096bb0865a654010c3a9ccce4470d8111058658a85c7f0028035ae838",
}
CASES = {
    "retry": ("A1,A1", "One debit and one linked outbox row after a sequential retry."),
    "overlap": ("A1,A1", "One debit and one linked outbox row after two overlapping calls."),
    "cancel": ("A1", "Training only. Roll back before commit and preserve effects after commit."),
    "rule-change": ("A4,A1", "Proposed v2. After insufficient stock, a different quantity conflicts."),
}


def _fixtures(folder, destination=None):
    for name, digest in FIXTURES.items():
        data = _read(folder / name)
        require(sha256(data).hexdigest() == digest, "changed training fixture")
        if destination:
            target = destination / name
            target.parent.mkdir(exist_ok=True)
            target.write_bytes(data)


def _counts(snapshot):
    return dict(stock=snapshot["inventory"]["rows"][0]["stock"],
                debits=len(snapshot["debits"]["rows"]), outbox=len(snapshot["outbox"]["rows"]))


def _service(root, case, defect):
    command, variant = {"retry": (outbox, "duplicate-event"), "overlap": (race, "stale-read"),
                        "cancel": (cancel, "ignore-before")}[case]
    args = Namespace(service=root / "outbox/reserve.py", store=root / uuid4().hex,
                     variant=variant if defect else "control", previous=None, check=None,
                     delay_ms=0, deny_read=None)
    report = command(args)
    status = "violated" if defect else "satisfied"
    require(report["status"] == status and not report["changed_rules"], "incomplete service pair")
    observations = []
    if case == "retry":
        require([s["step"] for s in report["steps"]] == [1, 2], "incomplete retry schedule")
        require(report["localization"]["located"] == int(defect), "missing retry regression")
        for step in report["steps"]:
            require(step["barrier"] == "committed" and step["reply"] == "reserved", "incomplete retry")
            observations.append(dict(step=step["step"], boundary=step["barrier"],
                                     reply=step["reply"], **_counts(step["snapshot"])))
    elif case == "overlap":
        require([r["record"]["plan"]["schedule"] for r in report["runs"]]
                == ["overlap", "overlap", "sequential"], "incomplete overlap schedule")
        for run in report["runs"]:
            record, result = run["record"], run["result"]
            overlap = record["plan"]["schedule"] == "overlap"
            require(result["overlap"]["status"] == ("satisfied" if overlap else "unknown")
                    and result["status"] == (status if overlap else "satisfied")
                    and len(result.get("extra_transactions", [])) == int(overlap and defect),
                    "unconfirmed overlap")
            require(all(check["status"] in ("satisfied", "violated")
                        for step in result["steps"] for check in step["checks"].values()),
                    "missing overlap observation")
            timeline = [[e["phase"], e.get("step")] for e in record["events"]]
            observations.append(dict(schedule=timeline, **_counts(record["final"])))
    else:
        require([r["result"]["phase"] for r in report["runs"]] == ["before", "after"],
                "incomplete cancellation schedule")
        for run in report["runs"]:
            record, result = run["record"], run["result"]
            early = result["phase"] == "before"
            require(result["status"] == (status if early else "satisfied")
                    and result["boundary"] == ("rollback" if early and not defect else "commit"),
                    "unconfirmed cancellation")
            observations.append(dict(schedule=[e["type"] for e in record["events"]],
                                     **_counts(record["final"])))
    return report["revision"], report["status"], observations


def _change(root, defect):
    data = (root / "change/reserve.py").read_bytes()
    if defect:
        # Keep v2's annotations. Regress only the response after a rejected quantity.
        data = data.replace(b'return "conflict"', b'return "reserved"', 1)
    program = root / "candidate.py"
    program.write_bytes(data)
    report = impact(Namespace(program=program, plan=root / "change/plan.json", previous=None, check=None))
    manifest = report["manifest"]
    require(report["status"] != "stale" and not manifest["fallback"] and not manifest["review_issue"],
            "unavailable rule-change evidence")
    pair = report["repeatability"]["pairs"]["A4,A1"]
    status = "violated" if defect else "satisfied"
    # The scorer lists the injected violation itself as an error on each run.
    expected_errors = ["run 1: violated", "run 2: violated"] if defect else []
    require(pair["outcomes"] == [status, status] and pair["errors"] == expected_errors
            and len(report["runs"]) == 2,
            "incomplete change pair")
    observations = []
    for run in report["runs"]:
        require(run["error"] is None, "incomplete change execution")
        packets = protocol.observations(run["wire"].encode(), run["run"], "python", impact_runs.TRACES)
        replies = [packet["reply"] for trace, _, _, packet in packets if trace == 1]
        require(replies == ["insufficient", "reserved" if defect else "conflict"], "wrong change trace")
        observations.append(dict(schedule=["A4", "A1"], replies=replies))
    return report["revision"], pair["outcomes"][0], observations


def _pairs(root):
    tasks, answers = [], {}
    for case, (actions, rule) in CASES.items():
        candidates = []
        for defect in (False, True):
            start = perf_counter_ns()
            if case == "rule-change":
                revision, status, observations = _change(root, defect)
            else:
                revision, status, observations = _service(root, case, defect)
            elapsed = perf_counter_ns() - start
            identifier = uuid4().hex
            candidates.append(dict(id=identifier, observations=observations))
            answers[identifier] = dict(case=case, revision=revision, status=status, verification_ns=elapsed)
        require(len({answers[c["id"]]["revision"] for c in candidates}) == 2, "indistinct versions")
        SystemRandom().shuffle(candidates)
        tasks.append(dict(case=case, actions=actions.split(","), initial_stock=3, rule=rule,
                          candidates=candidates))
    require(len(answers) == 8, "incomplete corpus")
    return tasks, answers


def corpus(args):
    scope = dict(method="training-corpus", local=True, ci_eligible=False, code_checked=False,
                 owner_decision=dict(status="pending"), total_pairs=len(CASES))
    if args.store.exists() or args.store.is_symlink():
        raise ValueError("use a new directory for the corpus")
    start = perf_counter_ns()
    try:
        with TemporaryDirectory(prefix="examples-") as directory:
            root = Path(directory)
            _fixtures(args.examples, root)
            preparation = perf_counter_ns() - start
            tasks, answers = _pairs(root)
            _fixtures(root)
            _fixtures(args.examples)
    except (OSError, ValueError, RecursionError, KeyError, TypeError, IndexError):
        return dict(scope, status="unknown", pairs=0, reason="incomplete or changed training fixtures or runs")
    blind = dict(version=1, scope="local training", pairs=tasks)
    key = dict(version=1, tasks=fingerprint(blind), preparation_ns=preparation, answers=answers)
    # A fresh private directory and a single final rename prevent partial task exports.
    args.store.mkdir(mode=0o700)
    with TemporaryDirectory(dir=args.store) as directory:
        bundle = Path(directory) / "bundle"
        bundle.mkdir(mode=0o700)
        for name, data in (("tasks", blind), ("answers", key)):
            (bundle / (name + ".json")).write_text(json.dumps(data, indent=2) + "\n")
        bundle.rename(args.store / "bundle")
    return dict(scope, status="satisfied", pairs=len(tasks), candidates=len(answers),
                tasks="bundle/tasks.json", key="bundle/answers.json", digest=key["tasks"])
