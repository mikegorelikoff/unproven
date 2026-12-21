# Working in Unproven

For implementation or verification requests, read [the Unproven skill](skills/unproven/SKILL.md). Handle the mapping, checks, regression tests and recheck yourself. Work within the requested scope. Keep spec decisions and unresolved assumptions visible to the caller.

- Derive code evidence from the current body. A comment, a source digest or a rule restatement cannot discharge its own obligation.
- Distinguish logical implication, code under assumptions and executed observations. Return `unknown` for unsupported paths and missing observations. Report changed rules separately from implementation edits.
- For adapter changes cover a correct function, a body mutation, a weakened rule under the same ID and an unsupported path.
- Keep baselines and reports private. Execute only reviewed local fixtures. Payment tests use a synthetic in-memory gateway and integer cents.
- Follow [the test guide](CONTRIBUTING.md) and report what ran, what failed and what was skipped.
