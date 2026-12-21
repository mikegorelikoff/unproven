<p align="center">
  <img src="docs/assets/unproven.svg" alt="Unproven — Executable contracts for coding agents" width="100%">
</p>

<p align="center">
  <a href="https://github.com/mikegorelikoff/unproven/actions/workflows/checks.yml"><img src="https://github.com/mikegorelikoff/unproven/actions/workflows/checks.yml/badge.svg" alt="Agent checks"></a>
  <a href="#quickstart"><img src="https://img.shields.io/badge/Python-3.13-355d93" alt="Python 3.13"></a>
  <a href="#language-support"><img src="https://img.shields.io/badge/languages-10-126b5c" alt="10 languages"></a>
  <a href="skills/unproven/SKILL.md"><img src="https://img.shields.io/badge/agent_skill-Unproven-5746a6" alt="Unproven agent skill"></a>
</p>

<p align="center">
  <a href="#quickstart"><strong>Quickstart</strong></a> ·
  <a href="docs/agents.md">Connect an agent</a> ·
  <a href="docs/verification.md">How it works</a> ·
  <a href="examples">Examples</a> ·
  <a href="CONTRIBUTING.md">Contribute</a>
</p>

**Give your coding agent a requirement. Get back a failing example, a fix and the evidence for it.**

A ticket says “return the date exactly seven days later.” The agent writes `day + 6`. Unproven can show the mismatch at day zero. If the agent edits the rule to make the code pass, Unproven flags the change for review.

Unproven is a local CLI and a portable [agent skill](skills/unproven/SKILL.md). Your existing spec-driven development (SDD) workflow supplies the requirement. The agent writes rules in ordinary source comments and checks the implementation against them.

## Quickstart

Install [uv](https://docs.astral.sh/uv/), then run the demo. It uses a temporary copy and needs no API key or model.

```sh
git clone https://github.com/mikegorelikoff/unproven.git
cd unproven
uv sync --locked --python 3.13
uv run --locked python scripts/demo.py
```

```text
repair    CAL-7   day 0 returned 6, expected 7
observed  CAL-7   day + 7 meets the rule within the declared bounds
stale     CAL-7   changing == to >= requires review
```

The [demo](scripts/demo.py) introduces an off-by-one error, restores the correct implementation, then weakens the rule. All three checks use the same baseline. The [regression test](examples/sdd/calendar/tests/test_calendar_days.py) also exercises every integer day in the declared range.

## Ask your agent

Open the checkout in your coding agent and give it this task.

> Use the Unproven skill. In a temporary copy of `examples/sdd/calendar`, change the implementation to add six days. Reproduce the violation of CAL-7, fix it without changing the rule, and show me the counterexample and the limits of the check.

The agent handles the task file, original baseline and recheck. For another project, point the agent at a local issue, story or spec. [Connect your workflow →](docs/agents.md)

## A contract lives beside the code

```python
# @contract deadline/v1
# @requires first_day: day >= -10000
# @requires last_day: day <= 10000
# @ensures seven_days: result == day + 7
def deadline(day):
    return day + 7
```

```sh
uv run unproven check-code examples/sdd/calendar/calendar_days.py --goal seven_days
```

This returns `conditional`. The checker reads the return expression from the function body and checks it under the reported integer bounds. The [task file](examples/sdd/calendar/task.json) links that goal to an exact quote in the [spec](examples/sdd/calendar/story.md).

## Pick a question

| Question | Start here | What you get |
| --- | --- | --- |
| Does the code meet the rule? | [Python deadline](examples/sdd/calendar) | A counterexample or a result for the translated paths |
| What does the function actually return? | [Go payment](examples/payment/payment.go) | A return-value check and a separate local gateway exercise |
| Can a retry emit two events? | [Reservation in ten languages](examples/reserve) | Executed traces, including a deliberate duplicate |
| What happens when two requests overlap? | [SQLite outbox](examples/outbox/reserve.py) | Recorded schedules, committed writes and a sequential control |
| Does the model cover every transition? | [Reservation graph](examples/reserve/graph.json) | A finite model with eight states and 48 transitions |

[Run the examples and interpret the results →](docs/verification.md)

## Language support

Python · TypeScript · JavaScript · Go · Java · C# · C · C++ · PHP · Ruby

All ten adapters cover [a small scalar return fragment](tests/code_matrix.py) and the [reservation fixtures](examples/reserve). Larger functions, side effects and runtime checks have distinct limits. An unsupported path or a missing observation yields `unknown`. A changed rule invalidates the original binding.

> [!IMPORTANT]
> Run executable examples only from trusted sources. A successful check covers its stated assumptions or the traces that ran. A reviewer still owns the meaning and completeness of the specification.

## Explore

- [Agent integration](docs/agents.md) covers the JSON protocol, result codes and trust boundary.
- [Verification guide](docs/verification.md) separates formula checks, code checks and observed effects.
- [Contributing](CONTRIBUTING.md) covers local tests, Docker and adding an adapter.
- [Issues](https://github.com/mikegorelikoff/unproven/issues) are open for reproducible bugs and new use cases.
