#!/usr/bin/env python3
"""Bind a text specification to named Contracts goals and recheck a candidate."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


EXIT = {"bound": 0, "observed": 0, "repair": 1, "invalid": 2, "unknown": 3, "stale": 4}
CLI_EXIT = {"valid": 0, "satisfied": 0, "unchanged": 0, "conditional": 0,
            "changed": 1, "violated": 1, "counterexample": 1, "invalid": 2,
            "unknown": 3, "stale": 4}


class Stop(Exception):
    def __init__(self, status, reason, **details):
        self.result = dict(status=status, reason=reason, **details)


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Stop("invalid", message)


def require(condition, reason):
    if not condition:
        raise Stop("invalid", reason)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def unique(items):
    result = {}
    for key, value in items:
        require(key not in result, f"duplicate JSON key {key}")
        result[key] = value
    return result


def decode(raw):
    return json.loads(raw, object_pairs_hook=unique)


def local(name):
    require(isinstance(name, str) and name and not Path(name).is_absolute(),
            "use a relative project path")
    path = Path(name).resolve()
    require(path.is_relative_to(Path.cwd()), f"path outside project: {name}")
    return path


def read(name):
    path = local(name)
    if not path.is_file():
        raise Stop("unknown", f"missing input: {name}")
    return path.read_bytes()


def invoke(*args):
    cli = shutil.which("unproven")
    if not cli:
        raise Stop("unknown", "installed unproven CLI unavailable")
    try:
        job = subprocess.run([cli, *args], capture_output=True, stdin=subprocess.DEVNULL,
                             timeout=90, check=False)
        data = decode(job.stdout)
    except (ValueError, subprocess.TimeoutExpired, OSError) as exc:
        raise Stop("unknown", f"cannot read {args[0]} result: {exc}") from exc
    if (not isinstance(data, dict) or data.get("local") is not True
            or data.get("command") != args[0] or CLI_EXIT.get(data.get("status")) != job.returncode):
        raise Stop("unknown", f"inconsistent {args[0]} result")
    return data


def inputs(args):
    raw = read(args.task)
    task = decode(raw)
    require(isinstance(task, dict) and set(task) == {"version", "spec", "checks"}
            and type(task["version"]) is int and task["version"] == 1, "expected version 1, spec, checks")
    checks = task["checks"]
    require(isinstance(checks, list) and checks, "empty check list")
    files = {}
    ids = set()
    for item in checks:
        require(isinstance(item, dict) and all(isinstance(v, str) and v.strip() for v in item.values()),
                "check fields must be nonempty strings")
        method = item.get("method")
        require(method in ("code", "samples", "manual"), "unsupported method")
        fields = {"id", "quote", "method"}
        require(set(item) == (fields if method == "manual" else fields | {"source", "goal"}),
                "unexpected or missing check fields")
        require(item["id"] not in ids, "duplicate check ID")
        ids.add(item["id"])
        if method != "manual":
            name = item["source"]
            if name not in files:
                files[name] = read(name)
    return task, digest(raw), read(task["spec"]), files


def describe(name, content):
    data = invoke("validate", str(local(name)))
    if data["status"] != "valid":
        raise Stop("unknown", data.get("reason", "cannot bind source"), source=name)
    if data["sha256"] != digest(content):
        raise Stop("stale", "source changed during validation", source=name)
    require(len(data["contracts"]) == 1, "expected one unambiguous contract per source")
    return data["contracts"][0]


def save(path, record):
    raw = json.dumps(record, ensure_ascii=False, sort_keys=True).encode()
    with os.fdopen(os.open(local(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
        stream.write(raw)
    return digest(raw)


def assess(item, rule, content, trusted):
    name = item["source"]
    filename = str(local(name))
    if item["method"] == "code":
        data = invoke("check-code", filename, "--goal", rule["id"].rsplit("/", 1)[1])
        if (data.get("source_sha256") != digest(content)
                or data.get("method") != "code-ir" or data.get("goal", {}).get("id") != rule["id"]):
            raise Stop("unknown", "unbound code result", source=name)
        outcome = {"conditional": "observed", "counterexample": "repair"}.get(data["status"], "unknown")
    else:
        if local(name) not in trusted:
            return dict(status="unknown", reason="sample execution requires explicit trusted path")
        data = invoke("verify", filename)
        if (data.get("sha256") != digest(content) or data.get("method") != "bounded-samples"
                or data.get("variant") != "control"):
            raise Stop("unknown", "unbound sample result", source=name)
        rows = [r for r in data["rules"] if r["id"] == rule["id"]]
        outcome = "unknown"
        if data["status"] == "violated":
            outcome = "repair"
        elif (data["status"] == "satisfied" and len(rows) == 1 and rows[0]["hits"] > 0
              and rows[0]["status"] == "satisfied" and data["steps"] == data["observed_steps"] > 0):
            outcome = "observed"
    return dict(status=outcome, evidence=data)


def run(args):
    task, revision, spec, files = inputs(args)
    spec_sha = digest(spec)
    checking = args.action == "check"
    changes = {}
    if checking:
        raw = read(args.baseline)
        if digest(raw) != args.pin:
            raise Stop("stale", "baseline digest changed")
        base = decode(raw)
        if base["task"] != revision or base["spec"] != spec_sha:
            raise Stop("stale", "task mapping or specification changed")
        # Compare actual source nodes, including dependencies and checkpoint positions.
        with tempfile.TemporaryDirectory() as temp:
            for name, content in files.items():
                previous = Path(temp) / ("baseline" + Path(name).suffix)
                previous.write_bytes(base["sources"][name].encode())
                delta = invoke("diff", str(previous), str(local(name)))
                if delta["status"] not in ("changed", "unchanged"):
                    raise Stop("unknown", "cannot compare rules", source=name, comparison=delta)
                if delta["previous"] != digest(previous.read_bytes()) or delta["current"] != digest(content):
                    raise Stop("stale", "source changed during comparison", source=name)
                changes[name] = delta
        if any(change["changed_rules"] for change in changes.values()):
            raise Stop("stale", "rules changed. Review the specification before rebinding", changes=changes)
    trusted = {local(name) for name in getattr(args, "trust_sample", [])}
    contracts = {name: describe(name, content) for name, content in files.items()}
    text = spec.decode()
    rows = []
    for item in task["checks"]:
        quote = item["quote"]
        pos = text.find(quote)
        require(pos >= 0 and text.find(quote, pos + 1) == -1, f"missing or ambiguous quote: {item['id']}")
        row = dict(item, spec_line=text.count("\n", 0, pos) + 1)
        if item["method"] == "manual":
            row.update(status="unknown", reason="requires independent evidence")
        else:
            name = item["source"]
            matches = [r for r in contracts[name]["rules"] if r["id"] == item["goal"]]
            require(len(matches) == 1, f"unbound goal: {item['goal']}")
            rule = matches[0]
            require(rule["kind"] not in ("requires", "assume"), "a premise cannot discharge a goal")
            row.update(rule=rule, status="bound")
        rows.append(row)
    if checking:
        for row in rows:
            if row["method"] != "manual":
                row.update(assess(row, row["rule"], files[row["source"]], trusted))
    if inputs(args)[1:] != (revision, spec, files):
        raise Stop("stale", "inputs changed during check")
    result = dict(task_sha256=revision, spec=task["spec"], spec_sha256=spec_sha,
                  sources={n: digest(data) for n, data in files.items()}, checks=rows)
    if not checking:
        pin = save(args.baseline, dict(task=revision, spec=spec_sha,
                                      sources={n: data.decode() for n, data in files.items()}))
        return dict(result, status="bound", pin=pin, next_action="check")
    if digest(read(args.baseline)) != args.pin:
        raise Stop("stale", "baseline changed during check")
    status = next((state for state in ("repair", "unknown")
                   if any(r["status"] == state for r in rows)), "observed")
    return dict(result, changes=changes, status=status, pin=args.pin,
                next_action={"repair": "fix_code", "unknown": "obtain_evidence",
                             "observed": "return_to_workflow"}[status])


def main():
    parser = Parser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="action", required=True)
    for name in ("bind", "check"):
        cmd = commands.add_parser(name, allow_abbrev=False)
        cmd.add_argument("task")
        cmd.add_argument("baseline")
        if name == "check":
            cmd.add_argument("--pin", required=True)
            cmd.add_argument("--trust-sample", action="append", default=[])
    try:
        result = run(parser.parse_args())
    except Stop as stop:
        result = stop.result
    except (OSError, ValueError, KeyError, TypeError, IndexError) as exc:
        result = dict(status="invalid", reason=str(exc))
    result.setdefault("next_action", {"stale": "review_changes", "unknown": "obtain_evidence"}.get(
        result["status"], "fix_mapping"))
    print(json.dumps(dict(result, protocol="contracts-sdd/v1", local=True, ci_eligible=False,
                          owner_approved=False, scope="mapped goals only"), ensure_ascii=False))
    return EXIT[result["status"]]


if __name__ == "__main__":
    sys.exit(main())
