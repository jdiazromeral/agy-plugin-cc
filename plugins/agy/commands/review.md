---
description: Review a target (working tree, staged, or branch diff) with agy, or preview the prompt with --dry-run
argument-hint: '[--repo <path>] [--dry-run] [--background] [--scope auto|working-tree|staged|branch] [--base <ref>] [--model <model>] [--effort <low|medium|high|xhigh|max>] [--json] [--timeout <seconds>]'
allowed-tools: Bash(python3:*)
---

Run:

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/agy_companion.py" review $ARGUMENTS
```

Run it with the Bash tool's `timeout: 600000`: the companion waits up to 300s
for agy, longer than the tool's default. If the user passes `--timeout` above
570, use `run_in_background: true` instead and present the output when the
task finishes.

Present the companion's output to the user verbatim — do not paraphrase or
summarize what it reports.

`--repo <path>` names the repository to act on when the session is rooted
somewhere else — a multi-repo workspace root, say. Omit it and the current
working directory is used, exactly as before. Resolve the user's shorthand
(`@lab/foo`, `lab/foo`) to a real path before passing it; do not guess a
repo the user did not name. It bounds agy's *writes* only — agy still walks
up to parent `AGENTS.md`/`CONTEXT.md` regardless of cwd.

Without `--dry-run` or `--background`, this resolves the review target
(working tree, staged changes, or a branch diff), launches `agy` once as a
blocking foreground run bound to the vendored `agy-review` agent, and
renders the findings it reports as a table with P0-P3 priorities alongside
its overall correctness verdict. Return agy's output verbatim — do not
paraphrase or summarize a review.

With `--dry-run`, it resolves and sizes the review target and prints the
exact prompt that would be sent to `agy`, without invoking it.

A working-tree review sends new untracked files too. Files that look like
secrets, symlinks, binaries, and anything past 64 KB are not sent in full: a
`note:` line names them. Include that line in what you present.

With `--background`, it launches `agy` detached (writing to a persistent
log under this repo's state dir) and returns immediately, printing the job
id instead of waiting for and rendering the review. Check progress later
with `/agy:status`.

`--model <model>` and `--effort <low|medium|high|xhigh|max>` are optional passthroughs;
forward them to steer review model selection and reasoning depth.

`--timeout <seconds>` raises the foreground subprocess timeout past its
300s default for this one run. Rejected together with `--background`,
which has no timeout ceiling.
