"""One local JSON diagnostic per command."""
from argparse import Action, ArgumentParser
from hashlib import sha256
import json
from pathlib import Path
import sys

from .graph import graph

EXITS = {"valid": 0, "implied": 0, "satisfied": 0, "unchanged": 0, "conditional": 0,
         "violated": 1, "counterexample": 1, "changed": 1, "invalid": 2,
         "unknown": 3, "stale": 4}


class Parser(ArgumentParser):
    def error(self, message):
        raise ValueError(message)


class Once(Action):
    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest) is not None:
            parser.error(f"duplicate {option_string}")
        setattr(namespace, self.dest, values)


def arguments(argv):
    parser = Parser(prog="unproven" if Path(sys.argv[0]).name == "unproven" else "contracts", description="Local diagnostics only. Run trusted samples only.")
    commands = parser.add_subparsers(dest="command", required=True)
    finite = commands.add_parser("graph", allow_abbrev=False,
                                 help="check a saved reserve/v1 graph without running the application")
    finite.add_argument("table", type=Path, help="transition graph or saved expand output")
    finite.add_argument("--assumptions", type=Path, action=Once, help="submitted premise and goal map (JSON)")
    finite.add_argument("--max-edges", type=int, action=Once, help="stop after N transitions (default 48)")
    finite.add_argument("--controls", action="store_true", help="repeat four graph controls twice")
    finite.add_argument("--check", type=Path, action=Once, help="recompute an archived graph diagnosis")
    # Keep the independent checker usable without the source interpreter and adapters.
    if argv and argv[0] == "graph":
        args = parser.parse_args(argv)
        if args.max_edges is not None and not 0 <= args.max_edges <= 2**53 - 1:
            parser.error("--max-edges requires a nonnegative portable integer")
        return args

    from .compare import LANGUAGES
    from .runners import GROUPS
    from .samples import RESERVE

    score = commands.add_parser("score", allow_abbrev=False, help="blindly assess a synthetic study")
    score.add_argument("plan", type=Path)
    score.add_argument("--examples", type=Path, action=Once, required=True)
    score.add_argument("--store", type=Path, action=Once, required=True)
    score.add_argument("--digest", action=Once, required=True, help="digest from the original study receipt")

    study = commands.add_parser("study", allow_abbrev=False, help="run isolated synthetic pairs without a model")
    study.add_argument("plan", type=Path)
    study.add_argument("--examples", type=Path, action=Once, required=True)
    study.add_argument("--store", type=Path, action=Once, required=True)

    replay_model = commands.add_parser("model-replay", allow_abbrev=False,
                                       help="repeat a graph counterexample on trusted local reserve programs")
    replay_model.add_argument("table", type=Path)
    replay_model.add_argument("--assumptions", type=Path, action=Once)
    for name in LANGUAGES:
        replay_model.add_argument("--" + name, type=Path, required=True, action=Once)

    cancellation = commands.add_parser("cancel", allow_abbrev=False,
                                       help="observe A1 cancellation using a training rule only")
    cancellation.add_argument("service", type=Path, help="trusted local Python reserve handler")
    target = cancellation.add_mutually_exclusive_group(required=True)
    target.add_argument("--store", type=Path, action=Once, help="new directory for isolated SQLite files")
    target.add_argument("--check", type=Path, action=Once, help="audit saved observations without execution")
    cancellation.add_argument("--variant", choices=("control", "ignore-before", "lost-ack"), action=Once)
    cancellation.add_argument("--deny-read", choices=("all", "outbox"), action=Once)
    pairs = commands.add_parser("corpus", allow_abbrev=False,
                                help="generate four local training pairs from the bundled example versions")
    pairs.add_argument("examples", type=Path, help="trusted examples directory")
    pairs.add_argument("--store", type=Path, action=Once, required=True, help="new private directory")
    concurrent = commands.add_parser("race", allow_abbrev=False,
                                     help="compare two overlapping A1 runs with a sequential control")
    concurrent.add_argument("service", type=Path, help="trusted local Python reserve handler")
    target = concurrent.add_mutually_exclusive_group(required=True)
    target.add_argument("--store", type=Path, action=Once, help="new directory for three SQLite files")
    target.add_argument("--check", type=Path, action=Once, help="recheck saved observations without execution")
    concurrent.add_argument("--variant", choices=("control", "stale-read"), action=Once)
    concurrent.add_argument("--delay-ms", type=int, action=Once, help="delay second reader by 0–1000 ms")
    concurrent.add_argument("--deny-read", choices=("all", "outbox"), action=Once)
    service = commands.add_parser("outbox", allow_abbrev=False,
                                  help="observe two calls to a trusted local Python reserve service")
    service.add_argument("service", type=Path)
    service.add_argument("--store", type=Path, action=Once, required=True, help="new directory for SQLite")
    service.add_argument("--variant", choices=("control", "duplicate-event", "rollback"), action=Once)
    service.add_argument("--deny-read", choices=("all", "outbox"), action=Once)
    service.add_argument("--previous", type=Path, action=Once, help="compare revisions and run afresh")
    change = commands.add_parser("impact", allow_abbrev=False,
                                 help="review changed reserve inputs on a trusted local program")
    change.add_argument("plan", type=Path)
    change.add_argument("program", type=Path)
    reuse = change.add_mutually_exclusive_group()
    reuse.add_argument("--previous", type=Path, action=Once, help="compare revisions and run afresh")
    reuse.add_argument("--check", type=Path, action=Once, help="recheck recorded runs without execution")
    gate = commands.add_parser("accept", allow_abbrev=False,
                               help="check a trusted reserve build against a separate training plan")
    gate.add_argument("plan", type=Path, help="protected plan.json outside the build")
    gate.add_argument("build", type=Path, help="directory with reserve.py, reserve.ts, requirements.json")
    gate.add_argument("--cost-micros", type=int, action=Once, help="session cost, required except with --check")
    gate.add_argument("--blind-output", type=Path, action=Once, help="create a separate blind evaluator record")
    audit = gate.add_mutually_exclusive_group()
    audit.add_argument("--check", type=Path, action=Once, help="audit a saved run without granting a new decision")
    audit.add_argument("--timeout", action="store_true", help="record a session stopped at its time limit")
    local = commands.add_parser("probe", allow_abbrev=False,
                                help="retry one reported reserve violation on a trusted program")
    local.add_argument("reference", type=Path, help="original source of reserve/v1 annotations")
    local.add_argument("report", type=Path, help="saved compare report")
    local.add_argument("--requirements", type=Path, action=Once, required=True)
    local.add_argument("--program", type=Path, action=Once, required=True)
    local.add_argument("--language", choices=LANGUAGES, action=Once, required=True)
    local.add_argument("--variant", choices=RESERVE.variants, action=Once, required=True)
    local.add_argument("--goal", action=Once, required=True, help="full obligation ID, e.g. reserve/v1/INV-1")
    matrix = commands.add_parser("qualify", allow_abbrev=False,
                                 help="exercise a group of trusted reserve adapters twice")
    matrix.add_argument("--group", choices=GROUPS, action=Once, help="default: base (Python and TypeScript)")
    matrix.add_argument("--timeout-ms", type=int, action=Once,
                        help="per-process limit for additional adapters (1–90000, default 10000)")
    matrix.add_argument("reference", type=Path, nargs="?", help="reserve/v1 rules, unless using --profile")
    matrix.add_argument("--requirements", type=Path, action=Once, help="required with reference")
    for language in GROUPS["all"]:
        matrix.add_argument("--" + language.replace("_", "-"), type=Path, action=Once)
    mode = matrix.add_mutually_exclusive_group()
    mode.add_argument("--check", type=Path, action=Once, help="check saved qualification without running adapters")
    mode.add_argument("--profile", action=Once, metavar="JSON", help="probe integer, wide and optional only")
    paired = commands.add_parser("compare", allow_abbrev=False,
                                 help="compare trusted reserve programs against one local candidate")
    paired.add_argument("reference", type=Path, help="source of reserve/v1 annotations")
    for name in ("requirements", "python", "typescript"):
        paired.add_argument("--" + name, type=Path, action=Once, required=True)
    paired.add_argument("--variant", action=Once, choices=("all", *RESERVE.variants))
    prior = paired.add_mutually_exclusive_group()
    prior.add_argument("--replay", type=Path, action=Once, help="repeat saved prefixes")
    prior.add_argument("--previous", type=Path, action=Once, help="compare revisions and run afresh")
    for name in ("validate", "prove", "check-code", "verify", "replay", "diff", "expand"):
        sub = commands.add_parser(name, allow_abbrev=name != "expand")
        sub.add_argument("source", type=Path)
        if name == "expand":
            sub.add_argument("--requirements", action=Once, type=Path, required=True)
            sub.add_argument("--trace", action=Once, help="one to three reserve actions, e.g. A4,A1")
            sub.add_argument("--previous", action=Once, type=Path, help="prior expansion or test owner decision")
        if name in ("prove", "check-code"):
            sub.add_argument("--goal", required=True)
        if name == "prove":
            sub.add_argument("--assume", help="comma-separated clause IDs (default: direct dependencies)")
        if name in ("verify", "replay"):
            sub.add_argument("--variant")
        if name == "replay":
            sub.add_argument("report", type=Path)
        if name == "diff":
            sub.add_argument("new", type=Path)
    return parser.parse_args(argv)


def replay(args):
    from .evidence import identity
    from .protocol import decode
    from .source import diff, parse_source
    from .runtime import verify
    from .code_ir import check_code

    previous = decode(args.report.read_bytes(), report=True)
    method = previous.get("method")
    static = method == "code-ir"
    if not isinstance(method, str) or method not in {"bounded-samples", "replay", "code-ir"}:
        raise ValueError("expected a code or execution report")
    data = args.source.read_bytes()
    digest = sha256(data).hexdigest()
    if digest != previous.get("source_sha256" if static else "sha256"):
        return dict(status="stale", method="replay", reason="source changed", sha256=digest)
    source = parse_source(args.source, data=data)
    if not static:
        return verify(source, args.variant, previous)
    if args.variant is not None:
        raise ValueError("static replay does not run a variant")
    goal = previous.get("goal")
    if not isinstance(goal, dict) or not isinstance(goal.get("id"), str):
        raise ValueError("missing static goal")
    name = goal["id"].rsplit("/", 1)[-1]
    if (goal["id"] != f"{source.single().id}/{name}" or
            previous.get("fingerprint") != identity(source, method="code-ir", goal=name)):
        return dict(status="stale", method="replay", reason="goal or verifier changed", sha256=digest)
    return check_code(source, name)


def dispatch(args):
    if args.command == "graph":
        return graph(args)

    if args.command == "score":
        from .decision import score
        return score(args)

    if args.command == "study":
        from .study import study
        return study(args)

    if args.command == "model-replay":
        from .model_replay import model_replay
        return model_replay(args)

    from .accept import accept
    from .cancel import cancel
    from .code_ir import check_code
    from .corpus import corpus
    from .compare import compare
    from .expand import expand
    from .impact import impact
    from .outbox import outbox
    from .predicate import prove
    from .probe import probe
    from .qualify import qualify
    from .race import race
    from .runtime import verify
    from .source import diff, parse_source

    if args.command == "cancel":
        return cancel(args)
    if args.command == "corpus":
        return corpus(args)
    if args.command == "race":
        return race(args)
    if args.command == "outbox":
        return outbox(args)
    if args.command == "impact":
        return impact(args)
    if args.command == "accept":
        return accept(args)
    if args.command == "probe":
        return probe(args)
    if args.command == "qualify":
        return qualify(args)
    if args.command == "compare":
        return compare(args)
    if args.command == "replay":
        return replay(args)
    source = parse_source(args.source)
    if args.command == "validate":
        return dict(status="valid", method="source", **source.describe())
    if args.command == "expand":
        return expand(source, args.requirements, args.trace, args.previous)
    if args.command == "check-code":
        return check_code(source, args.goal)
    if args.command == "prove":
        assumptions = None if args.assume is None else [x.strip() for x in args.assume.split(",") if x]
        return dict(prove(source.single(), args.goal, assumptions), sha256=source.digest)
    if args.command == "diff":
        return diff(source, parse_source(args.new))
    return verify(source, args.variant or "control")


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    try:
        result = dispatch(arguments(argv))
    except (OSError, ValueError, RecursionError) as error:
        result = dict(status="invalid", reason=str(error))
    print(json.dumps(dict(result, local=True, command=argv[0] if argv else None)))
    if result.get("export_error"):
        return EXITS["invalid"]
    return EXITS[result["status"]]
