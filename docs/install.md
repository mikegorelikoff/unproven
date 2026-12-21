# Project installation for coding agents

[User prompt](../README.md#install-in-your-project) · [Agent protocol](agents.md) · [Skill](../skills/unproven/SKILL.md)

This is the agent's runbook for macOS or Linux. Run it from the root of the user's existing Git project. Keep the application environment, package manifests, tracked configuration and global agent settings intact. Do not commit installation files.

## 1. Check the target

- Confirm the working directory is the intended project root. Record the current Git status. Identify the active agent from the session or existing project conventions.
- Check for Git and [uv](https://docs.astral.sh/uv/). Use a trusted Python 3.13 or let uv provision one where permitted. Do not install system packages or ask for API keys. Report any unavailable prerequisite.
- Inspect existing paths before writing. Stop on unrelated files, symlinks to other projects or tracked content at the proposed destinations. Never replace an existing skill or environment. On a repeat request reuse the verified installation and run the checks again. Installing does not imply updating.
- Keep `.unproven/` private. For an ordinary Git checkout, add the following patterns **only for new paths you create** to the local exclude file reported by `git rev-parse --git-path info/exclude`. Preserve existing content and avoid duplicate entries. This file may be shared by worktrees. If local exclusions are unavailable, explain the constraint before writing any private reports.

```gitignore
/.unproven/
/.agents/skills/unproven
/.claude/skills/unproven
```

## 2. Install a private checkout

Use the canonical repository below. For an existing installation, verify the remote and working tree before reusing it. Inspect the installation instructions and package settings before running code. The tool has its own locked environment.

```sh
git clone --depth 1 https://github.com/mikegorelikoff/unproven.git .unproven/tool
(cd .unproven/tool && uv sync --locked --python 3.13)
```

Run the clone only on first install. Stop on failure. If the current project already **is** Unproven, use its own checkout and skip the clone and skill links.

## 3. Connect the current agent

Create only the link for the client in use, after checking the destination is absent. Use the existing link if it already resolves to the same skill. Do not follow a foreign link or overwrite a conflicting file.

For [Codex](https://developers.openai.com/codex/skills/) use the project skills directory.

```sh
mkdir -p .agents/skills
ln -s ../../.unproven/tool/skills/unproven .agents/skills/unproven
```

For [Claude Code](https://code.claude.com/docs/en/skills) use its project skills directory.

```sh
mkdir -p .claude/skills
ln -s ../../.unproven/tool/skills/unproven .claude/skills/unproven
```

For another client, or if skill discovery or symlinks are unavailable, read `.unproven/tool/skills/unproven/SKILL.md` directly for each task. Give the user that relative path. Avoid editing their existing agent instructions. A readable link alone does not confirm that a client loaded the skill.

## 4. Check the installation

Run the following in a subshell from the user's project root. The private PATH applies only to these checks.

```sh
(
  set -e
  tool="$PWD/.unproven/tool"
  export PATH="$tool/.venv/bin:$PATH"
  test -r "$tool/skills/unproven/SKILL.md"
  test "$(command -v unproven)" = "$tool/.venv/bin/unproven"
  unproven --help
  python "$tool/scripts/demo.py"
)
```

Expect `repair` for six days, `observed` after restoring seven days and `stale` for the weaker rule. The demo uses a temporary copy. Confirm that the selected link resolves to the skill file, inspect Git status again and check local exclusions. Report the installed revision, skill path, demo outcomes, and any unverified discovery step. Never report that the user's application passed based on the demo.

## 5. Use it on real work

Stay in the user's project root when mapping requirements. Resolve the skill and executable from the same trusted checkout. Reapply this environment for each bridge invocation, including after a new session.

```sh
(
  tool="$PWD/.unproven/tool"
  export PATH="$tool/.venv/bin:$PATH"
  SKILL="$tool/skills/unproven"
  python "$SKILL/scripts/sdd.py" --help
)
```

Use the [skill instructions](../skills/unproven/SKILL.md) and [protocol](agents.md). Put the task map and snapshots under `.unproven/` unless the project specifies a different private directory. Paths inside the map remain relative to the project root. Never run the application's own tests under the tool's Python environment. Use the project's normal test runner separately.

On an explicit update request, verify a clean tool checkout and the expected origin. Fetch and fast-forward only, refresh the locked environment and repeat the demo. Preserve existing baselines and recheck affected tasks. On a removal request, identify owned links and the private checkout first. Preserve user evidence, unrelated exclusions and application files. Never delete the entire `.unproven/` directory as a shortcut.
