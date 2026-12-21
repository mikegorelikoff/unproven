"""Bindings and input domains of the three trusted local sample adapters.

The wire projection translates actual measurements. Expected transitions live
in source annotations, never here or in the comparison loop.
"""
from dataclasses import dataclass
from itertools import product
from pathlib import Path
import os
import sys


@dataclass(frozen=True)
class Sample:
    operation: str
    function: str
    variants: tuple
    traces: list
    fields: dict
    reply_codes: dict | None = None

    def check_continuity(self, prior, facts, key_changed):
        """A reset is valid only between traces. Compare the same physical keys."""
        swapped = {"Units": "Other", "Other": "Units"} if key_changed else {}
        for field in self.fields:
            # A missing input is handled per dependent clause in check_step.
            # Only compare the states when the current snapshot was observed.
            if not field.startswith("old.") or field not in facts:
                continue
            name = field[4:]
            previous = "new." + swapped.get(name, name)
            if previous not in prior or prior[previous] != facts[field]:
                raise ValueError(f"state discontinuity: {field} vs previous {previous}")

    def project(self, action, step, record):
        observed = record.get("facts")
        if not isinstance(observed, dict) or set(observed) - self.fields.keys():
            raise ValueError("unexpected fact fields")
        facts = {"first": step == 1}
        for name, value in observed.items():
            if type(value) is not self.fields[name]:
                raise ValueError(f"invalid type for {name}")
            facts[name] = value
        delta = record.get("delta")
        if delta is not None and type(delta) is not list:
            raise ValueError("invalid effect journal")
        if self.reply_codes:
            facts["req.Units"] = action["units"]
            if "reply" in record:
                reply = record["reply"]
                if type(reply) is not str or reply not in self.reply_codes:
                    raise ValueError("unrecognized reply")
                facts["result.Reply"] = self.reply_codes[reply]
            if delta is not None:
                if any(type(key) is not str for key in delta):
                    raise ValueError("invalid event")
                facts["effects.Count"] = len(delta)
                facts["effects.SameKey"] = all(key == action["key"] for key in delta)
        else:
            facts["req.Cents"] = action["cents"]
            if delta is not None:
                if any(type(n) is not int for n in delta):
                    raise ValueError("invalid gateway journal")
                facts["effects.Charges"] = len(delta)
                facts["effects.Amount"] = sum(delta)
        return facts


ACTIONS = [{"key": k, "units": n} for k, n in product("AB", (1, 2, 4))]
RESERVE = Sample(
    "reserve/v1", "reserve", ("control", "duplicate-event", "ignore-conflict", "missing-journal"),
    [list(t) for length in (1, 2, 3) for t in product(ACTIONS, repeat=length)],
    {f"{when}.{field}": int for when in ("old", "new") for field in ("Stock", "Units", "Other")},
    {"reserved": 1, "conflict": 2, "insufficient": 3},
)
PAYMENT = Sample(
    "payment.accept/v1", "Accept", ("control", "duplicate-charge", "wrong-amount", "missing-journal"),
    [[{"key": "K", "cents": 1500}, {"key": "K", "cents": 1500}]],
    {"old.Paid": bool, "new.Paid": bool, "result.Cents": int},
)
SAMPLES = {"go": PAYMENT, "python": RESERVE, "typescript": RESERVE}


def select(source):
    contract = source.single()
    sample = SAMPLES.get(source.language)
    if not sample or (sample.operation, sample.function) != (contract.id, contract.function):
        raise ValueError("no local adapter for this operation, language or function")
    if source.language == "go" and contract.node.type != "function_declaration":
        raise ValueError(f"{source.path}:{contract.line}: expected package function {sample.function}")
    source.require_unique_entry(contract)
    return sample


def instrument(source):
    lines = source.data.split(b"\n")
    for clause in source.single().rules.values():
        if clause.kind == "assert":
            line = lines[clause.line - 1]
            if not line.lstrip().startswith(b"// @assert "):
                raise ValueError(f"{source.path}:{clause.line}: expected standalone // @assert")
            # Only the parser's integer source location varies in this fixed probe.
            lines[clause.line - 1] = f"observePoint({clause.line}, req, paid)".encode()
    return b"\n".join(lines)


def prepare(source, directory):
    directory = Path(directory)
    env = os.environ.copy()
    if source.language == "go":
        (directory / "main.go").write_bytes(instrument(source))
        cache = env.get("GOCACHE") or str(directory / "cache")
        env.update(GOPROXY="off", GOWORK="off", GOCACHE=cache, GOFLAGS="", GOTOOLCHAIN="local")
        return ["go", "run", "main.go"], env
    if source.language == "python":
        (directory / "main.py").write_bytes(source.data)
        return [sys.executable, "-I", "-B", "main.py"], env
    if source.language == "typescript":
        (directory / "main.mts").write_bytes(source.data)
        env.pop("NODE_OPTIONS", None)
        return ["node", "--experimental-strip-types", "main.mts"], env
    raise ValueError("unsupported runtime")
