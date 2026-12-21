# Contributing to Unproven

A good bug report starts with a small function, its rule, a single command and the JSON field that surprised you. Please use synthetic inputs. Remove local paths, private specifications, source snapshots and credentials from reports.

Read the [code of conduct](CODE_OF_CONDUCT.md) and [security policy](SECURITY.md). For questions, see [support](SUPPORT.md).

## Ask your agent

> Prepare a patch for this issue in a separate branch. Show a failing example first, keep the requirement fixed, and report the checks you ran, the assumptions and any missing tools. Let me review the patch before sharing.

<details>
<summary>Test commands for agents and maintainers</summary>

## Fast checks

From the repository root with [uv](https://docs.astral.sh/uv/) installed, run the same checks as [GitHub Actions](.github/workflows/checks.yml).

```sh
uv sync --locked --python 3.13
uv run --locked python scripts/demo.py
uv run --locked python -m unittest discover -s integration -v
(cd examples/sdd/calendar && ../../../.venv/bin/python -m unittest discover -s tests -v)
```

The demo uses a temporary copy. Integration tests exercise the JSON handoff, including changed rules, unsupported paths and explicit permission for sample execution.

## Full regression

```sh
uv run --python 3.13 python -m unittest discover -s tests -v
```

Language-specific tests need their local toolchains. The [Docker build](Dockerfile.qualification) lists the runtimes and native libraries. To exercise all ten reservation adapters in a separate environment with Docker Compose, run the following from the root.

```sh
./scripts/qualify-docker
```

Building downloads base images and dependencies. The qualification container runs without network access and uses temporary writable storage. It collects two runs, checks controls and runs the regression suite. Look under `dist/qualification.*/` for the result or diagnostics. Keep these records local.

</details>

## Changes to a checker or adapter

1. State the supported syntax, types, paths and effects. List what must remain unknown.
2. Exercise a correct implementation and change its body while keeping the comments fixed. Keep the failing input as a regression.
3. Weaken a rule under its existing ID. Make sure a check against the original baseline reports the change.
4. Exercise an unsupported path and a missing observation. Preserve the difference between unobserved behavior and an observed absence of effects.

The [acceptance fixture](examples/acceptance/plan.json) pins its inputs and [verifier revision](src/contracts/accept_plan.py). When changing a pinned component, review the change independently and explain any updated fingerprint in the pull request.

## Website

The static site lives in [site/](site/). Its installation prompt should match the one in the README. Check both the home page and the direct `?install` link on desktop and mobile. Verify copying, keyboard dismissal and the manual copy fallback.

The maintainer publishes the contents of `site/` to the root of `gh-pages` with Git subtree. Keep publication separate from work on a pull request.

## Pull requests

Link the affected requirement, summarize what the check establishes and include the commands you ran. Call out any toolchain you could not run. Use only the bundled local gateway for payment tests.
