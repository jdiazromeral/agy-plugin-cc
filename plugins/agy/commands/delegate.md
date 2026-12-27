---
description: Delegate a task to agy (foreground or --background, fresh or --resume)
argument-hint: '[--repo <path>] [--background] [--resume|--fresh] [--model <model>] [--effort <low|medium|high|xhigh|max>] [--timeout <seconds>] <task for agy>'
allowed-tools: Bash(python3:*)
disable-model-invocation: true
---

Raw user request:
$ARGUMENTS

Run the companion once, with the routing flags below. Pass the task word for
word through a **quoted heredoc**, never on the command line, where the shell
would mangle or execute quotes, backticks and `$`:

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/agy_companion.py" delegate [flags] - <<'AGY_TASK'
<task text>
AGY_TASK
```

If the text itself contains a line `AGY_TASK`, pick another delimiter: that line would
end the heredoc and the shell would run the rest.

Use the Bash tool's `run_in_background: true`, because agy often outlasts the
tool's time limit. Tell the user it is running, wait for the completion
notice, then read the task's output and present it verbatim — do not
paraphrase or summarize it. If the run failed, present its error and stop.

Flags:

- `--background`: forward it when the user supplies it. The companion then
  detaches agy and prints a job id at once, so run this one as a normal
  foreground Bash call. Check progress later with `/agy:status`.
- `--resume`: forward it when the user supplies it, or when their wording
  clearly means "continue" ("keep going", "pick up where it left off"). It
  resumes this repo's last delegate conversation; if agy did not really resume
  it, the companion reports an error.
- `--fresh`: means the default, a new conversation. Do not forward it.
- `--repo <path>`: forward it whenever the session is rooted outside the
  target repo — a multi-repo workspace root, say — resolving the user's
  shorthand (`@lab/foo`, `lab/foo`) to a real path first. Never guess a repo
  the user did not name: this run writes without confirmation. Omitted, the
  companion uses the current working directory.
- `--model`, `--effort` and `--timeout <seconds>`: forward only when the user
  supplies them. `--timeout` raises the companion's 300s limit for this run
  and cannot be combined with `--background`, which has no limit.

If the user did not supply a task, ask what agy should work on first. Do not
do the task yourself, inspect the repo for it, or poll `/agy:status`.

Security note: the companion always launches agy with
`--dangerously-skip-permissions --sandbox` (see README.md's `/agy:delegate`
section) — the delegated agent writes and runs commands in the target repo
without per-action confirmation. No argument to this command changes that.
