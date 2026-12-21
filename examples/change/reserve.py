"""Proposed shortage policy for local impact analysis. Only the control variant is used."""
import json
import sys


# @contract reserve/v2
# @requires initial: !first || (old.Stock == 3 && old.Units == 0 && old.Other == 0 && old.Rejected == 0)
# @ensures other: new.Other == old.Other
# @case REQ-1: old.Rejected == 0 && old.Units == 0 && old.Stock >= req.Units => result.Reply == 1 && new.Stock == old.Stock - req.Units && new.Units == req.Units && new.Rejected == 0 && effects.Count == 1 && effects.SameKey
# @case REQ-3: old.Rejected == 0 && old.Units == 0 && old.Stock < req.Units => result.Reply == 3 && new.Stock == old.Stock && new.Units == 0 && new.Rejected == req.Units && effects.Count == 0
# @case INV-1: old.Units == req.Units => result.Reply == 1 && new.Stock == old.Stock && new.Units == old.Units && new.Rejected == 0 && effects.Count == 0
# @case REQ-2: (old.Units != 0 && old.Units != req.Units) || (old.Rejected != 0 && old.Rejected != req.Units) => result.Reply == 2 && new.Stock == old.Stock && new.Units == old.Units && new.Rejected == old.Rejected && effects.Count == 0
def reserve(state, key, units, variant):
    if key in state["rejected"]:
        if state["rejected"][key] == units:
            return None  # No owner decision for a repeated shortage.
        return "conflict"
    if key in state["accepted"]:
        if state["accepted"][key] != units:
            return "conflict"
    elif units <= state["stock"]:
        state["stock"] -= units
        state["accepted"][key] = units
        state["events"].append(key)
    else:
        state["rejected"][key] = units
        return "insufficient"
    return "reserved"


def snapshot(prefix, state, key):
    other = "B" if key == "A" else "A"
    return {prefix + ".Stock": state["stock"],
            prefix + ".Rejected": state["rejected"].get(key, 0),
            prefix + ".Units": state["accepted"].get(key, 0),
            prefix + ".Other": state["accepted"].get(other, 0)}


def emit(**data):
    print(json.dumps(data))


def profile(value):
    result = {"integer": value["integer"], "wide": value["wide"]}
    if "optional" in value:
        result["optional"] = value["optional"]
    return result


def main():
    run = None
    for line in sys.stdin:
        trace = json.loads(line)
        if run is None:
            run = trace["run"]
            emit(type="capabilities", run=run, version=1, observer="python")
        number = trace["trace"]
        state = dict(stock=3, accepted={}, rejected={}, events=[])
        emit(type="reset", run=run, trace=number, ok=True)
        if trace["variant"] == "profile/v1":
            emit(type="observe", run=run, trace=number, step=1, call=f"{number}:1",
                 complete=True, value=profile(trace["steps"][0]))
            continue
        for step, action in enumerate(trace["steps"], 1):
            key = action["key"]
            facts = snapshot("old", state, key)
            before = list(state["events"])
            reply = reserve(state, key, action["units"], trace["variant"])
            facts.update(snapshot("new", state, key))
            observation = dict(type="observe", run=run, trace=number, step=step,
                               call=f"{number}:{step}", complete=True, facts=facts,
                               points={}, reply=reply)
            if trace["variant"] != "missing-journal":
                observation["events_before"] = before
                observation["events"] = list(state["events"])
                if state["events"][:len(before)] == before:
                    observation["delta"] = state["events"][len(before):]
            emit(**observation)
    emit(type="close", run=run, ok=True)


if __name__ == "__main__":
    main()
