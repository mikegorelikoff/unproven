# Reporting a vulnerability

Security fixes target the current `main` branch. Reproduce only in a disposable local project with synthetic data.

Please report security issues privately. If the [Security tab](https://github.com/mikegorelikoff/unproven/security) offers **Report a vulnerability**, use it. Otherwise, email the public contact on [the maintainer's GitHub profile](https://github.com/mikegorelikoff) with the subject **Unproven security**. Please keep sensitive details out of public issues and pull requests.

Include the affected revision, operating system, runtime, minimal reproduction, observed impact and any workaround. Redact local paths and secrets. Keep full baselines, reports and private source on your own machine. Allow time for investigation and coordinated disclosure.

## Execution and data boundaries

- Source checks and sample execution have different risks. Executable fixtures can run code with your account's permissions. Review all source before authorizing a sample.
- A task map cannot grant permission to execute a file. Only trust specific reviewed paths. Use a disposable environment for unfamiliar code.
- Baselines include source text. Reports may contain paths, examples and counterexamples. Keep them out of public Git history.
- A pin detects a changed snapshot when the caller preserves the original pin independently. Anyone able to change both can replace the comparison point.
- Use only the bundled local gateway for payment exercises. Never supply real payment details.
