"""Generate two independent local check-code runs or validate a saved comparison."""
from argparse import ArgumentParser, SUPPRESS
from contextlib import chdir, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
import tempfile

from contracts.cli import main
from contracts.evidence import identity
from contracts.protocol import decode
from contracts.source import LANGUAGES, parse_source


IDENTITY = {
    "go": "package sample\n// @contract identity/v1\n// @ensures identity: result == x\nfunc Identity(x int64) int64 { return x }",
    "python": "# @contract identity/v1\n# @ensures identity: result == x\ndef identity(x):\n    return x",
    "typescript": "// @contract identity/v1\n// @ensures identity: result == x\nfunction identity(x: number): number { return x; }",
    "javascript": "// @contract identity/v1\n// @ensures identity: result == x\nfunction identity(x) { return x; }",
    "c": "// @contract identity/v1\n// @ensures identity: result == x\nint identity(int x) { return x; }",
    "cpp": "// @contract identity/v1\n// @ensures identity: result == x\nint identity(int x) { return x; }",
    "ruby": "# @contract identity/v1\n# @ensures identity: result == x\ndef identity(x)\n return x\nend",
    "php": "<?php\n// @contract identity/v1\n// @ensures identity: result == x\nfunction identity(int $x): int { return $x; }",
    "java": "class Example {\n// @contract identity/v1\n// @ensures identity: result == x\nstatic int identity(int x) { return x; }\n}",
    "c_sharp": "class Example {\n// @contract identity/v1\n// @ensures identity: result == x\nstatic int Identity(int x) { return x; }\n}",
}
GOAL = "identity/v1/identity"
EXPECTED = {"identity": "conditional", "mutation": "counterexample",
            "branch": "unknown", "weakened": "conditional"}


def branch_statement(language):
    ref = "$x" if language == "php" else "x"
    return {
        "python": "if x == 0:\n        return 1\n    ",
        "ruby": "return 1 if x == 0\n ",
        "go": "if x == 0 { return 1 }\n ",
    }.get(language, f"if ({ref} == 0) return 1; ")


def controls(language):
    text = IDENTITY[language] + "\n"
    ref = "$x" if language == "php" else "x"
    return {
        "identity": text,
        "mutation": text.replace("return " + ref, "return " + ref + " + 1"),
        "branch": text.replace("return ", branch_statement(language) + "return "),
        "weakened": text.replace("result == x", "result >= x"),
    }


def filename(language, label):
    return label + next(ext for ext, name in LANGUAGES.items() if name == language)


def cli(*args):
    with redirect_stdout(StringIO()) as output:
        code = main(list(args))
    result = json.loads(output.getvalue())
    expected = {"conditional": 0, "counterexample": 1, "changed": 1, "unknown": 3, "stale": 4}
    if result["local"] is not True or expected.get(result["status"]) != code:
        raise ValueError(f"{args} returned {code}: {result}")
    return result


def collect():
    """Run inside a fresh working directory. Reuse only the direct-return report for replay."""
    for language in IDENTITY:
        original = filename(language, "identity")
        saved = Path("original.json")
        for control, text in controls(language).items():
            file = filename(language, control)
            Path(file).write_bytes(text.encode())
            result = cli("check-code", file, "--goal", "identity")
            row = {k: result[k] for k in ("language", "method", "scope", "source_sha256",
                                           "fingerprint", "status")}
            row.update(control=control, goal=result["goal"]["id"], predicate=result["goal"]["predicate"])
            if control == "identity":
                saved.write_text(json.dumps(result))
            else:
                change = cli("diff", original, file)
                row.update(previous=cli("replay", file, str(saved))["status"],
                           changed_rules=sorted(change["changed_rules"]),
                           implementation_changed=change["implementation_changed"])
            if control == "mutation" and result["status"] == "counterexample":
                row.update(failed=result["failed"]["id"], witness=result["witness"],
                           expression=result["ir"][-1]["expression"]["source"])
            elif control == "branch" and result["status"] == "unknown":
                row.update(reason=result["reason"], unresolved=result["unresolved"]["source"])
            yield row


def clean_run():
    try:
        data = subprocess.check_output([sys.executable, "-I", __file__, "--run"], timeout=90)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
        # Preserve complete rows even if the worker stopped halfway through a write.
        data = (error.stdout or b"").rpartition(b"\n")[0]
        rows = [json.loads(line) for line in data.splitlines()]
        return rows + [{"run_error": type(error).__name__}]
    return [json.loads(line) for line in data.splitlines()]


def expected_record(row, language, control):
    text = controls(language)[control].encode()
    source = parse_source(filename(language, control), data=text)
    weaker = control == "weakened"
    expected = dict(method="code-ir", scope="conditional normal return", status=EXPECTED[control],
                    source_sha256=source.digest, goal=GOAL,
                    fingerprint=identity(source, method="code-ir", goal="identity"),
                    predicate="result >= x" if weaker else "result == x")
    if control != "identity":
        expected.update(previous="stale", implementation_changed=not weaker,
                        changed_rules=[GOAL] if weaker else [])
    if control == "mutation":
        witness = row.get("witness")
        if not isinstance(witness, dict) or type(witness.get("x")) is not int:
            return False
        x = witness["x"]
        if not -10000 <= x <= 10000 or type(witness.get("result")) is not int or witness["result"] != x + 1:
            return False
        expected.update(failed=GOAL, expression="$x + 1" if language == "php" else "x + 1")
    if control == "branch":
        expected.update(reason="expected a single direct return, no additional paths or statements",
                        unresolved=branch_statement(language).strip())
    return all(type(row.get(k)) is type(v) and row[k] == v for k, v in expected.items())


def compare(runs):
    pairs = {(language, control): [[], []] for language in IDENTITY for control in EXPECTED}
    errors = []
    if not isinstance(runs, list) or len(runs) != 2:
        errors.append("expected two runs")
        runs = runs[:2] if isinstance(runs, list) else []
    for i, rows in enumerate(runs):
        if not isinstance(rows, list):
            errors.append(f"invalid run {i + 1}")
            continue
        for row in rows:
            if isinstance(row, dict) and "run_error" in row:
                errors.append(f"run {i + 1}: {row['run_error']}")
                continue
            key = (row.get("language"), row.get("control")) if isinstance(row, dict) else ()
            if not all(isinstance(part, str) for part in key) or key not in pairs:
                errors.append(f"unexpected record {key} in run {i + 1}")
                continue
            pairs[key][i].append(row)
    matched = 0
    for (language, control), (first, second) in pairs.items():
        name = f"{language}/{control}"
        if len(first) != 1 or len(second) != 1:
            errors.append(f"{name}: expected one record per run, got {len(first)} and {len(second)}")
        elif first != second or not all(expected_record(row, language, control) for row in first + second):
            errors.append(f"{name}: mismatched or invalid record")
        else:
            matched += 1
    return dict(matched_pairs=matched, expected_pairs=40, errors=errors)


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--check", type=Path, help="check a saved matrix against the current fixtures and verifier")
    parser.add_argument("--run", action="store_true", help=SUPPRESS)
    args = parser.parse_args()
    if args.run:
        with tempfile.TemporaryDirectory() as root, chdir(root):
            for record in collect():
                print(json.dumps(record), flush=True)
    else:
        if args.check:
            data = decode(args.check.read_bytes(), report=True)
        else:
            data = dict(local=True, isolation="separate interpreter and working directory per run",
                        fixture="tests/code_matrix.py", runs=[clean_run(), clean_run()])
        summary = compare(data.get("runs"))
        if data.get("local") is not True:
            summary["errors"].append("expected a local diagnostic")
        print(json.dumps(summary if args.check else dict(data, **summary), indent=2))
        sys.exit(bool(summary["errors"]))
