"""Run the trusted fixtures with the installed CLI and print a compact, portable summary."""
import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

EXAMPLES = Path(__file__).resolve().parents[1] / "examples/reserve"
FILES = {"python": "py", "typescript": "ts", "javascript": "js", "ruby": "rb", "php": "php",
         "java": "java", "c_sharp": "cs", "go": "go", "c": "c", "cpp": "cpp"}
GROUPS = {"base": ("python", "typescript"), "dynamic": ("javascript", "ruby", "php"),
          "managed": ("java", "c_sharp", "go"), "native": ("c", "cpp"), "all": tuple(FILES)}


def run(group, directory, output, *extra):
    command = [Path(sys.executable).with_name("contracts"), "qualify", "reference.py",
               "--requirements", "requirements.json", "--group", group]
    for lang in GROUPS[group]:
        command.extend(["--" + lang.replace("_", "-"), "reserve." + FILES[lang]])
    with output.open("wb") as stream:
        result = subprocess.run([*command, *extra], cwd=directory, stdout=stream, timeout=600)
    report = json.loads(output.read_bytes())
    if (result.returncode not in (0, 3) or report["status"] != ("valid" if result.returncode == 0 else "unknown")
            or report["ci_eligible"] or report["code_checked"] or not report["local"]):
        raise ValueError(report.get("reason") or "invalid local qualification")
    return report


def collect(group):
    with tempfile.TemporaryDirectory() as temp:
        return collect_in(group, Path(temp))


def collect_in(group, folder):
    """Keep the original inputs and archive together for additional checks."""
    for lang in GROUPS[group]:
        name = "reserve." + FILES[lang]
        shutil.copyfile(EXAMPLES / name, folder / name)
    shutil.copyfile(EXAMPLES / "reserve.py", folder / "reference.py")
    shutil.copyfile(EXAMPLES / "requirements.json", folder / "requirements.json")
    raw = folder / "qualification.json"
    report = run(group, folder, raw)
    checked = run(group, folder, folder / "verified.json", "--check", raw)
    if report["checked_saved"] or not checked["checked_saved"]:
        raise ValueError("expected a fresh qualification followed by an archive check")
    for key in ("inputs", "score", "status", "pairs", "languages", "runs"):
        if report[key] != checked[key]:
            raise ValueError(f"{key} changed on recheck")
    return report


def summarize(report):
    languages = {}
    for lang, result in report["languages"].items():
        program = report["inputs"]["programs"][lang]
        item = dict(status=result["status"], source_sha256=program["source"], verifier=program["verifier"],
                    matched=result["matched"], total=result["total"])
        if result["reason"]:
            item["reason"] = result["reason"]
        if "reproduced" in result:
            item["reproduced"] = result["reproduced"]
        outcomes = []
        for run in report["runs"]:
            counts = {variant: {k: record[k] for k in ("observed_steps", "failed_traces", "unknown_traces")}
                      for variant, record in run["corpus"][lang].items()}
            samples = {row["case"]: row["status"] for row in run["records"] if row["language"] == lang}
            values = [probe["results"][lang]["status"] for probe in run["profiles"]]
            outcome = dict(corpus=counts, cases=samples, profiles=values)
            control = run["corpus"][lang]["control"]
            if "checkpoint" in control:
                outcome["checkpoint"] = control["checkpoint"]
            if lang in run["boundaries"]:
                bound = run["boundaries"][lang]
                outcome["boundary"] = dict(status=bound["status"], reason=bound["reason"],
                                           value=(bound["observation"] or {}).get("value"))
            outcomes.append(outcome)
        if len(outcomes) == 2 and outcomes[0] == outcomes[1]:
            item["both_runs"] = outcomes[0]
        else:
            item["runs"] = outcomes
        languages[lang] = item
    return dict(local=True, ci_eligible=False, summary=True, method=report["method"], group=report["group"],
                reference=report["reference"], owner_decision=report["owner_decision"]["status"],
                scope=report["scope"], status=report["status"], score=report["score"], languages=languages)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--group", choices=GROUPS, default="all")
    result = summarize(collect(parser.parse_args().group))
    print(json.dumps(result, indent=2, ensure_ascii=False))
    sys.exit(0 if result["status"] == "valid" else 3)
