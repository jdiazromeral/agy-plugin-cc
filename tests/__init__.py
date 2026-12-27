"""Keep the suite hermetic when it runs inside a live Claude Code session: the
plugin's SessionStart hook exports these into every Bash command, and reading
them would scope tests to that session and point them at its real state dir."""
import os

for _name in ("AGY_COMPANION_SESSION_ID", "AGY_COMPANION_DATA"):
    os.environ.pop(_name, None)
