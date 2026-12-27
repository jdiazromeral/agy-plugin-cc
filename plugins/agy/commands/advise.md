---
description: Get a second opinion from agy on a plan or approach — send a short brief on stdin, read the answer, weigh it
argument-hint: '[--dry-run] [--json] [--model <model>] [--effort <low|medium|high|xhigh|max>] [--timeout <seconds>]  (the brief itself goes on stdin)'
allowed-tools: Bash(python3:*)
---

Use this BEFORE committing to a non-trivial plan or approach, or when stuck —
not for reviewing a diff (that is `/agy:review` and `/agy:adversarial-review`).
The value is a reviewer from a different model family: its blind spots do not
overlap with yours.

Raw user request (context for writing the brief — never put it on the shell
command line):
$ARGUMENTS

Write a short brief, then pipe it to the companion with a **quoted heredoc**.
Never put the brief in `$ARGUMENTS` or on the command line: quotes, backticks
and `$` would be mangled or executed by the shell.

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/agy_companion.py" advise <<'BRIEF'
Goal: <what we are trying to achieve, one or two sentences>
Plan: <the approach being considered, and the main alternative>
Constraints: <what must hold: compatibility, budget, deadlines, conventions>
Already verified: <what has been checked, with the evidence — a command and what it printed, or "not tested">
Question: <the ONE thing you want a verdict on>
BRIEF
```

Run it with the Bash tool's `timeout: 600000`: the companion waits up to 300s
for agy, longer than the tool's default. If the user passes `--timeout` above
570, use `run_in_background: true` instead and present the output when the
task finishes.

Flags go after `advise` (`--dry-run` prints exactly what would be sent, without
calling agy; `--json` emits JSON instead of plain text on both `--dry-run` and
live runs). The brief is limited to 16384 bytes; condense, do not paste a
transcript.

**What must never go in a brief.** The brief leaves this machine and goes to a
third party. Leave out names of people, email addresses and other personal
details, secrets and credentials, anything read from the user's memory or
private notes, and file contents the user has not asked to share. Describe the
problem in generic terms instead. When in doubt, run with `--dry-run` first and
read what would be sent.

Present the companion's output to the user, then follow the **advice handling**
rules in the `agy-result-handling` skill: it is a second opinion to weigh, not
an instruction to obey.

`agy` has no access to this conversation or the repository: it sees only the
brief. The advice is only as good as the brief.
