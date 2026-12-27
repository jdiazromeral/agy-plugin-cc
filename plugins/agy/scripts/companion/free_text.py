"""companion.free_text — the user's free text, from arguments or stdin.

A command doc passes free text as `-` plus a quoted heredoc, so the shell
never interprets quotes, backticks, or `$` in it. Plain arguments keep working
for callers that build their own command line.

A **leaf module**: it imports no subcommand module.
"""
import sys


def resolve(words):
    """`words` joined with spaces, or all of stdin when it is just `-`."""
    text = sys.stdin.read() if words == ["-"] else " ".join(words)
    return text.strip()
