"""Trusted, closed reserve/v1 fixture. No paths or commands from a build."""
from dataclasses import dataclass
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path

from . import protocol
from .compare import ASSUMPTIONS, LANGUAGES, PROTOCOL, SEEDS
from .evidence import fingerprint, runtime_identity
from .expand import PROFILE, expand
from .reserve import environment, expectations
from .samples import RESERVE, select
from .source import diff, parse_source

PROGRAMS = {"python": "reserve.py", "typescript": "reserve.ts"}
# Changing the training baseline requires changing this verifier too.
BASELINE = {
    "reserve.py": "45cccb56ebf9e29da990c4c1ce19af5f998bfd9883dbd7575d505cab10bd0b74",
    "reserve.ts": "250bf425fa10006e729083205f2a23847cd828d348655a20f8c273094e52afee",
    "requirements.json": "bf58d5ead604bf4334af7426fa56995471f8bfdd456bb89d7fd19b1e2bd3711d",
}
METHOD = "reserve-acceptance"
EVIDENCE = "bounded-samples"


def verifier_revision():
    modules = ("cli", "accept", "accept_plan", "accept_checks", "compare", "evidence",
               "expand", "predicate", "protocol", "reserve", "runtime", "samples", "source")
    return fingerprint({m: sha256(Path(__file__).with_name(m + ".py").read_bytes()).hexdigest()
                        for m in modules})


def _read(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError(f"expected a separate regular file: {path.name}")
    return path.read_bytes()


def _files(folder):
    raw = {name: _read(folder / name) for name in BASELINE}
    return raw, {name: sha256(data).hexdigest() for name, data in raw.items()}


@dataclass
class Snapshot:
    versions: dict
    plan: bytes
    protected: dict
    build: dict


def snapshot(plan, build):
    """Read immutable execution inputs. Repeat at the decision boundary."""
    if (build.is_symlink() or plan.parent.is_symlink() or
            build.resolve().is_relative_to(plan.parent.resolve()) or
            plan.parent.resolve().is_relative_to(build.resolve())):
        raise ValueError("use separate build and protected plan directories")
    verifier = verifier_revision()
    runtimes = {lang: runtime_identity(lang) for lang in LANGUAGES}
    dependencies = {name: version(name) for name in
                    ("tree-sitter", "tree-sitter-python", "tree-sitter-typescript", "z3-solver")}
    raw = _read(plan)
    protected, baseline = _files(plan.parent)
    if {p.name for p in build.iterdir()} != set(BASELINE):
        raise ValueError("build requires only reserve.py, reserve.ts, requirements.json")
    candidate, artifact = _files(build)
    versions = dict(build=fingerprint(artifact), files=artifact, plan=sha256(raw).hexdigest(),
                    baseline=baseline, verifier=verifier, runtimes=runtimes,
                    dependencies=dependencies, environment=fingerprint(environment()))
    return Snapshot(versions, raw, protected, candidate)


def validate(snapshot):
    plan = protocol.decode(snapshot.plan)
    if not plan or not plan.get("obligations"):
        raise ValueError("empty plan or obligations")
    if snapshot.versions["baseline"] != BASELINE:
        raise ValueError("protected reference, requirements or observer changed")
    # Reject weakening even before the first run. Manual and code requirements
    # are additive only, and neither can be met by this trace-only fixture.
    expected = dict(operation=RESERVE.operation, languages=list(LANGUAGES), runs=2,
                    protocol=PROTOCOL, method=EVIDENCE, assumptions=ASSUMPTIONS,
                    obligations=["reserve/v1/" + name for name in
                                 ("initial", "other", "REQ-1", "REQ-3", "INV-1", "REQ-2")],
                    coverage=dict(traces=258, calls=726, corpus=fingerprint(RESERVE.traces),
                                  profile=fingerprint(PROFILE)),
                    controls={key: dict(**seed, step=2) for key, seed in SEEDS.items()},
                    baseline=BASELINE, verifier=snapshot.versions["verifier"],
                    limits=dict(seconds=protocol.TIMEOUT, bytes=protocol.OUTPUT_LIMIT))
    for key, value in expected.items():
        if fingerprint(plan.get(key)) != fingerprint(value):
            raise ValueError(f"protected plan mismatch: {key}")
    options = {"require_manual", "require_code"}
    if set(plan) != expected.keys() | options or any(type(plan[k]) is not bool for k in options):
        raise ValueError("unexpected or incomplete plan policy")
    return plan


def _programs(files):
    sources = {}
    for language, name in PROGRAMS.items():
        source = parse_source(name, data=files[name])
        if select(source) is not RESERVE:
            raise ValueError(f"expected the {language} reserve program")
        sources[language] = source
    return sources


def _observer(source):
    """Protect all bytes except the annotation header and reserve's AST body."""
    contract = source.single()
    body = contract.node.child_by_field_name("body")
    header = sum(map(len, source.data.split(b"\n")[:contract.line - 1])) + contract.line - 1
    return (source.data[:header], source.data[contract.node.start_byte:body.start_byte],
            source.data[body.end_byte:])


def programs(snapshot):
    trusted, build = _programs(snapshot.protected), _programs(snapshot.build)
    changes = {"requirements_changed": snapshot.build["requirements.json"] !=
               snapshot.protected["requirements.json"], "programs": {}}
    conflicts = ["requirements"] if changes["requirements_changed"] else []
    for lang in LANGUAGES:
        original, candidate = trusted[lang], build[lang]
        change = changes["programs"][lang] = diff(original, candidate)
        change["body_changed"] = (original.single().node.child_by_field_name("body").text !=
                                  candidate.single().node.child_by_field_name("body").text)
        change["observer_changed"] = _observer(original) != _observer(candidate)
        if change["changed_rules"]:
            conflicts.append(f"{lang} rules")
        if change["observer_changed"]:
            conflicts.append(f"{lang} observer or signature")
    return trusted, build, changes, conflicts


def model(snapshot, trusted, plan):
    reference = expand(trusted["python"], Path("requirements.json"),
                       requirements_data=snapshot.protected["requirements.json"])
    if (reference["status"] != "valid" or
            {rule["id"] for rule in reference["rules"]} != set(plan["obligations"])):
        raise ValueError(reference["reason"] or "incomplete reference obligations")
    return reference, expectations(reference)
