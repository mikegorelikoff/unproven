<p align="center">
  <img src="docs/assets/unproven.svg" alt="Unproven — Executable contracts for coding agents" width="100%">
</p>

<p align="center">
  <a href="https://github.com/mikegorelikoff/unproven/actions/workflows/checks.yml"><img src="https://github.com/mikegorelikoff/unproven/actions/workflows/checks.yml/badge.svg" alt="Agent checks"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache_2.0-435c73" alt="Apache License 2.0"></a>
  <a href="#install-in-your-project"><img src="https://img.shields.io/badge/Python-3.13-355d93" alt="Python 3.13"></a>
  <a href="#language-support"><img src="https://img.shields.io/badge/languages-10-126b5c" alt="10 languages"></a>
  <a href="skills/unproven/SKILL.md"><img src="https://img.shields.io/badge/agent_skill-Unproven-5746a6" alt="Unproven agent skill"></a>
</p>

<p align="center">
  <a href="https://mikegorelikoff.github.io/unproven/"><strong>Website</strong></a> ·
  <a href="#install-in-your-project"><strong>Install in your project</strong></a> ·
  <a href="https://github.com/mikegorelikoff/unproven/wiki">Wiki</a> ·
  <a href="https://github.com/mikegorelikoff/unproven/wiki/Agent-prompts">Agent prompts</a> ·
  <a href="examples">Examples</a> ·
  <a href="CONTRIBUTING.md">Contribute</a>
</p>

**Give your coding agent a requirement. Get back a failing example, a fix and the evidence for it.**

A ticket says “return the date exactly seven days later.” The agent writes `day + 6`. Unproven can show the mismatch at day zero. If the agent edits the rule to make the code pass, Unproven flags the change for review.

Unproven is a local CLI and a portable [agent skill](skills/unproven/SKILL.md). Your existing spec-driven development (SDD) workflow supplies the requirement. The agent writes rules in ordinary source comments and checks the implementation against them.

## Install in your project

Open **your existing project** in Codex, Claude Code or another coding agent with file and terminal access. [Copy the installation prompt](https://mikegorelikoff.github.io/unproven/?install) or paste the text below. The agent handles the installation and the test run.

```text
Install Unproven in this project from https://github.com/mikegorelikoff/unproven.
Follow docs/install.md from that repository. Set it up locally for my coding agent,
preserve my project settings and dependencies, and run the demo in isolation.
Show me where the skill is installed and what the three checks found.
Do not commit or push.
```

The [installation guide for agents](docs/install.md) targets macOS and Linux with Git, [uv](https://docs.astral.sh/uv/) and Python 3.13. Unproven keeps its own environment under `.unproven/tool/`. The demo uses a temporary copy. It requires no AI provider key.

| What the agent should report | Why |
| --- | --- |
| `repair` | Day 0 returned 6. The rule requires 7. |
| `observed` | The corrected body meets the original rule within the declared range. |
| `stale` | Changing equality to “at least” invalidates the original binding. |

[Installation help](https://github.com/mikegorelikoff/unproven/wiki/Installation) · [See the demo](scripts/demo.py) · [Read the skill](skills/unproven/SKILL.md)

## Give it real work

Replace the file name and requirement with your own. The agent writes the rules, mapping and tests.

```text
Use Unproven on the retry requirement in checkout.md.
Find the implementation. Show me a failing example, fix the code and add a test.
Keep the original rule fixed. Report what you checked and what remains unknown.
```

For a review without edits, try this instead.

```text
Use Unproven to review this change against the spec. Work in a temporary copy.
Show any changed rules separately from code changes. Leave my files untouched.
```

If your client cannot find the skill, ask it to read `.unproven/tool/skills/unproven/SKILL.md` and use the environment described in [the installation guide](docs/install.md).

## A contract lives beside the code

```python
# @contract deadline/v1
# @requires first_day: day >= -10000
# @requires last_day: day <= 10000
# @ensures seven_days: result == day + 7
def deadline(day):
    return day + 7
```

> Ask your agent to check the seven-day rule in the bundled calendar example and show the assumptions it used.

The code check returns `conditional`. The checker reads the return expression from the function body and checks it under the reported integer bounds. The [task file](examples/sdd/calendar/task.json) links that goal to an exact quote in the [spec](examples/sdd/calendar/story.md).

## Pick a question

| Question | Start here | What you get |
| --- | --- | --- |
| Does the code meet the rule? | [Python deadline](examples/sdd/calendar) | A counterexample or a result for the translated paths |
| What does the function actually return? | [Go payment](examples/payment/payment.go) | A return-value check and a separate local gateway exercise |
| Can a retry emit two events? | [Reservation in ten languages](examples/reserve) | Executed traces, including a deliberate duplicate |
| What happens when two requests overlap? | [SQLite outbox](examples/outbox/reserve.py) | Recorded schedules, committed writes and a sequential control |
| Does the model cover every transition? | [Reservation graph](examples/reserve/graph.json) | A finite model with eight states and 48 transitions |

[Try the walkthroughs in the Wiki →](https://github.com/mikegorelikoff/unproven/wiki/Worked-examples)

## Language support

Python · TypeScript · JavaScript · Go · Java · C# · C · C++ · PHP · Ruby

All ten adapters cover [a small scalar return fragment](tests/code_matrix.py) and the [reservation fixtures](examples/reserve). Larger functions, side effects and runtime checks have distinct limits. An unsupported path or a missing observation yields `unknown`. A changed rule invalidates the original binding.

> [!IMPORTANT]
> Run executable examples only from trusted sources. A successful check covers its stated assumptions or the traces that ran. A reviewer still owns the meaning and completeness of the specification.

## Explore

- [The Wiki](https://github.com/mikegorelikoff/unproven/wiki) has copyable prompts, examples and troubleshooting.
- [Agent integration](docs/agents.md) covers the JSON protocol, result codes and trust boundary.
- [Verification guide](docs/verification.md) separates formula checks, code checks and observed effects.
- [Contributing](CONTRIBUTING.md) covers local tests, Docker and adding an adapter.
- [Support](SUPPORT.md) · [Security](SECURITY.md) · [Code of conduct](CODE_OF_CONDUCT.md)

## License

Copyright 2026 Mihail Gorelikov. Licensed under the [Apache License 2.0](LICENSE). See [NOTICE](NOTICE).
