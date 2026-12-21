"""Show a counterexample, a repair and a changed rule in a disposable copy."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills/unproven/scripts/sdd.py"


def run(work, expected, *args):
    action, *options = args
    proc = subprocess.run(
        [sys.executable, SKILL, action, "task.json", "state.json", *options],
        cwd=work, capture_output=True, text=True, timeout=60,
    )
    if proc.returncode != expected:
        raise SystemExit(proc.stderr or proc.stdout or f"Unexpected exit {proc.returncode}")
    return json.loads(proc.stdout)


def demo(work):
    source = work / "calendar_days.py"
    correct = source.read_text()
    source.write_text(correct.replace("return day + 7", "return day + 6"))
    pin = run(work, 0, "bind")["pin"]
    check = ("check", "--pin", pin)
    failure = run(work, 1, *check)
    witness = failure["checks"][0]["evidence"]["witness"]
    day = witness["day"]
    if failure["status"] != "repair" or witness["result"] != day + 6:
        raise SystemExit("Expected a counterexample for the six-day implementation")
    print(f"repair    CAL-7   day {day} returned {witness['result']}, expected {day + 7}")

    source.write_text(correct)
    fixed = run(work, 0, *check)
    evidence = fixed["checks"][0]["evidence"]
    if fixed["status"] != "observed" or evidence["status"] != "conditional" or fixed["pin"] != pin:
        raise SystemExit("Expected conditional evidence under the original baseline")
    print("observed  CAL-7   day + 7 meets the rule within the declared bounds")

    source.write_text(correct.replace("result ==", "result >="))
    changed = run(work, 4, *check)
    rules = changed["changes"][source.name]["changed_rules"]
    if changed["status"] != "stale" or "deadline/v1/seven_days" not in rules:
        raise SystemExit("Expected the rule change to invalidate the baseline")
    print("stale     CAL-7   changing == to >= requires review")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        demo(shutil.copytree(ROOT / "examples/sdd/calendar", Path(folder) / "calendar"))
