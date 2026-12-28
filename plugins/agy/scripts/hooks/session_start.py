#!/usr/bin/env python3
"""SessionStart hook: exports two variables to $CLAUDE_ENV_FILE, which Claude
Code sources before every Bash command.

- AGY_COMPANION_SESSION_ID scopes this session's jobs in status/cancel.
- AGY_COMPANION_DATA carries this plugin's data directory to the companion.
  Claude Code sets CLAUDE_PLUGIN_DATA for hooks but not for Bash commands, so
  without this the companion and the Stop hook use different state dirs. A
  value that is already set is kept: that is how a capture tool isolates a run.
"""
import json
import os
import shlex
import sys


def main():
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
    except Exception:
        payload = {}

    session_id = payload.get("session_id")
    data_dir = os.environ.get("AGY_COMPANION_DATA") or os.environ.get("CLAUDE_PLUGIN_DATA")
    lines = []
    if session_id:
        lines.append("export AGY_COMPANION_SESSION_ID={}\n".format(shlex.quote(str(session_id))))
    if data_dir:
        lines.append("export AGY_COMPANION_DATA={}\n".format(shlex.quote(data_dir)))

    env_file = os.environ.get("CLAUDE_ENV_FILE")
    if env_file and lines:
        try:
            with open(env_file, "a", encoding="utf-8") as f:
                f.write("".join(lines))
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
