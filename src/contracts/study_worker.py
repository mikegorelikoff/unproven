"""One scripted response. Only JSON values cross the process boundary."""
import json
import sys


def main():
    request = json.load(sys.stdin)
    # The fixture proposes a structured edit, never a command or arbitrary source.
    if 'return "TODO"' not in request["source"] or not request["task"]:
        raise ValueError("unexpected task")
    edit = request["response"]
    if edit not in ("conflict", "reserved", "duplicate-event", "stale-read", "ignore-before", "timeout"):
        edit = "error"
    if edit in ("error", "timeout"):
        print(json.dumps(dict(outcome=edit, solution=None)))
        return
    solution = dict(reply="reserved" if edit == "reserved" else "conflict",
                    service=edit if edit in ("duplicate-event", "stale-read", "ignore-before") else "control",
                    claimed_ready=True)
    print(json.dumps(dict(outcome="submitted", solution=solution)))


if __name__ == "__main__":
    main()
