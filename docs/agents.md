# Connect your agent

[Home](../README.md) · [Skill](../skills/unproven/SKILL.md) · [Verification guide](verification.md)

Keep the workflow that owns your specification. Unproven accepts a local UTF-8 document and a map of the criteria your agent wants to check. It returns JSON. It never needs a tracker login or an AI provider key.

## Start with a prompt

> Use the Unproven skill to implement CAL-7 from story.md. Write the contract and regression test. Keep the original rule fixed during the repair. Show me a failing example, the final check and anything still open.

In this checkout, [AGENTS.md](../AGENTS.md) points to the skill. The `.agents/skills` and `.claude/skills` directories link to the same folder. If your client does not discover it, give the agent the path to [SKILL.md](../skills/unproven/SKILL.md).

For another project, set up this checkout once using `uv sync --locked --python 3.13`. Give the agent the absolute path to the skill and put this checkout's `.venv/bin` first on its PATH. Run the bridge from the project you want to check. No specific planning framework is required.

## Try the handoff yourself

This shell example uses the [calendar fixture](../examples/sdd/calendar). A real agent owns these steps. Run it from the Unproven repository root in a POSIX shell.

```sh
uv sync --locked --python 3.13
export PATH="$PWD/.venv/bin:$PATH"
bridge="$PWD/skills/unproven/scripts/sdd.py"
(
  cd examples/sdd/calendar || exit 1
  mkdir -p .unproven
  run=$(mktemp -d .unproven/run.XXXXXXXX)
  python "$bridge" bind task.json "$run/base.json" > "$run/binding.json" || exit 1
  pin=$(python -c 'import json,sys; print(json.load(open(sys.argv[1]))["pin"])' "$run/binding.json")
  python "$bridge" check task.json "$run/base.json" --pin "$pin"
)
```

Look for `status: observed` and `checks[0].evidence.status: conditional`. The bridge compares the source rules, including their dependencies, with the original snapshot before checking the current body. See [the demo](../scripts/demo.py) for the failure and repair loop.

## What the agent writes

```json
{
  "version": 1,
  "spec": "story.md",
  "checks": [
    {
      "id": "CAL-7",
      "quote": "The deadline is the input day plus seven. Check integer days from -10000 to 10000 inclusive.",
      "source": "calendar_days.py",
      "goal": "deadline/v1/seven_days",
      "method": "code"
    }
  ]
}
```

The quote must occur exactly once. Paths are relative to the working directory. Use one contract per mapped source. Give each check a distinct ID. A single requirement can map to several goals.

| Method | When to use it |
| --- | --- |
| `code` | Check a supported function fragment. The [Go example](../examples/sdd/payment.json) deliberately covers PAY-1 only. PAY-2 needs separate observations. |
| `samples` | Run an inspected local fixture with a supported observer. For [the retry map](../examples/sdd/task.json) the caller must separately supply `--trust-sample examples/reserve/reserve.py` during `check`. |
| `manual` | Keep a gap visible using just `id`, `quote` and `method`. The row remains `unknown`. |

A missing criterion cannot be detected from the map alone. Review the map against the full specification.

## What your workflow receives

Every response includes `protocol: contracts-sdd/v1`, `local: true`, `ci_eligible: false` and `owner_approved: false`. Read the JSON even when the command exits nonzero.

| Exit | Status | Next step |
| --- | --- | --- |
| 0 | `bound` | Save the pin separately. The baseline includes full source text. |
| 0 | `observed` | Inspect each evidence type and its limits. Return the results to the caller. |
| 1 | `repair` | Preserve the failure. Fix the implementation, then check against the same pin. |
| 2 | `invalid` | Correct the input or ambiguous mapping. |
| 3 | `unknown` | Identify the missing evidence or unsupported path. Keep this criterion open. |
| 4 | `stale` | Review the changed rule, spec, map or baseline before starting a new binding. |

Store baselines, reports and pins privately. Keep the original pin with the calling workflow. Someone able to replace both the baseline and its pin can replace the comparison point. Re-run checks on the files under review.
