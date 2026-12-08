"""companion.advise — `/agy:advise`: a second opinion from agy on a plan or
an approach, before the work is done.

Where `/agy:review` and `/agy:adversarial-review` judge a diff, this judges a
**brief**: a short, plugin-caller-authored statement of a goal, a plan, its
constraints, what is already verified, and the ONE question to answer. The
brief is read from **stdin** and is the only thing sent to agy.

Design decisions, each deliberate:

- **stdin, never argv or `$ARGUMENTS`.** A multi-paragraph brief carries
  quotes, backticks and `$`; an unquoted shell substitution would mangle or
  execute them. The caller feeds a quoted heredoc (`<<'BRIEF'`).
- **No repo attached.** `_launch_agy` is called with `repo_root=None`, so
  `_agy_command` leaves out `--add-dir`. The `agy-advisor` agent has no
  tools, so an attached repo would add nothing but exposure, and without it
  this works from a directory that is not a git repo. Note the standing
  caveat in AGENTS.md: agy walks up to parent `AGENTS.md`/`CONTEXT.md` from
  its cwd regardless — here its cwd is a temp **agent workspace**, not the
  caller's directory.
- **Size cap.** The brief is capped at `MAX_BRIEF_BYTES` so a transcript dump
  cannot leave the machine through this command.
- **Fail closed.** A silent fallback or unconfirmed bind is an error, never
  "advice": an answer from agy's default agent presented as the advisor's is
  the silently-wrong case AGENTS.md forbids.
- **Free text out.** The answer is printed as-is, not parsed as the review
  schema.

Measured (agy on this machine, 2026-11-21, the zero-quota probe from
AGENTS.md: `setup._bind_probe_command` with `--agent agy-advisor`, run from
a staged agent workspace and with NO `--add-dir`): the log carries no
fallback line, exactly like `agy-review` under the same probe, while a
made-up agent name does print `unknown agent`. That can only disprove a
fallback, never prove a bind. NOT measured: a live `agy-advisor` run that
reaches a `Created conversation` line. `advise` fails closed on an
unconfirmed bind in the meantime.

Reuses `review._launch_agy` (agent workspace staging, the bind check, the
print-timeout derivation) and `review._parse_review_stream` unchanged.
"""
import json
import sys

from companion.agent_workspace import AgentWorkspaceError
from companion.launch import _AGY_TIMEOUT_SECONDS, format_agy_error, positive_int_timeout
from companion.review import (
    AgyLaunchError,
    _launch_agy,
    _parse_review_stream,
)

HELP = (
    "Send a short brief (read from stdin) to agy for a second opinion on a plan "
    "or approach, or preview exactly what would be sent (--dry-run)."
)

# Self-declaring marker read by tools/lint.py's model-invocation check —
# advice only: no tools, no repo attached, never writes anywhere.
DANGEROUS = False

_AGY_AGENT_NAME = "agy-advisor"

# The brief is the only thing that leaves the machine; keep it a brief.
MAX_BRIEF_BYTES = 16384

_PROMPT_TEMPLATE = (
    "Give a second opinion on the brief below, per your system instructions. "
    "Answer only the one question it asks.\n"
    "\n"
    "<brief>\n{brief}\n</brief>\n"
)


def add_arguments(parser):
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Read and validate the brief, and print the prompt that would be sent to agy, "
        "without invoking it.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit a machine-readable JSON object instead of plain text "
        "(works with both --dry-run and live runs).",
    )
    parser.add_argument(
        "--timeout",
        type=positive_int_timeout,
        default=None,
        metavar="SECONDS",
        help="Foreground subprocess timeout in seconds (default: {}). Not forwarded unless "
        "supplied.".format(_AGY_TIMEOUT_SECONDS),
    )
    parser.add_argument(
        "--model",
        default=None,
        metavar="MODEL",
        help="Passthrough --model to agy. Not forwarded unless supplied.",
    )
    parser.add_argument(
        "--effort",
        default=None,
        metavar="EFFORT",
        help="Passthrough --effort to agy. Not forwarded unless supplied.",
    )


def _read_brief():
    """The brief from stdin, or None (after printing why) if there is none."""
    if sys.stdin.isatty():
        print(
            "error: no brief on stdin — pipe it in, e.g. a quoted heredoc "
            "(`advise <<'BRIEF' ... BRIEF`).",
            file=sys.stderr,
        )
        return None
    brief = sys.stdin.read()
    if not brief.strip():
        print("error: the brief is empty — nothing was sent to agy.", file=sys.stderr)
        return None
    size = len(brief.encode("utf-8"))
    if size > MAX_BRIEF_BYTES:
        print(
            "error: the brief is {} bytes; the limit is {} bytes — send a condensed brief, "
            "not a transcript. Nothing was sent to agy.".format(size, MAX_BRIEF_BYTES),
            file=sys.stderr,
        )
        return None
    return brief


def run(args):
    brief = _read_brief()
    if brief is None:
        return 1

    prompt = _PROMPT_TEMPLATE.format(brief=brief.strip())

    if args.dry_run:
        if args.json:
            print(json.dumps({
                "agent": _AGY_AGENT_NAME,
                "brief_bytes": len(brief.encode("utf-8")),
                "prompt": prompt,
            }))
        else:
            print("Would send to agy (agent {}):\n\n{}".format(_AGY_AGENT_NAME, prompt))
        return 0

    timeout = args.timeout if args.timeout is not None else _AGY_TIMEOUT_SECONDS
    try:
        bind_state, bind_proof, returncode, stdout_bytes, stderr_bytes = _launch_agy(
            None, prompt, agent_name=_AGY_AGENT_NAME, timeout=timeout,
            model=args.model, effort=args.effort,
        )
    except (AgyLaunchError, AgentWorkspaceError) as exc:
        print("error: {}".format(exc), file=sys.stderr)
        return 1

    if bind_state == "not_bound":
        print(
            "error: SILENT FALLBACK — agy did not bind the \"{}\" agent (log: {}); "
            "its output is not advice.".format(_AGY_AGENT_NAME, bind_proof),
            file=sys.stderr,
        )
        return 1

    if bind_state == "unknown":
        print(
            "error: UNCONFIRMED BIND — could not verify agy bound the \"{}\" agent "
            "(log: {}); its output is not advice.".format(_AGY_AGENT_NAME, bind_proof),
            file=sys.stderr,
        )
        return 1

    stdout_text = stdout_bytes.decode("utf-8", errors="replace")
    if returncode != 0:
        stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()
        formatted_err = format_agy_error(stderr_text) if stderr_text else "(no stderr)"
        suffix = " with no output" if not stdout_text.strip() else ""
        print(
            "error: agy bound the \"{}\" agent but exited {}{}: {}".format(
                _AGY_AGENT_NAME, returncode, suffix, formatted_err
            ),
            file=sys.stderr,
        )
        return 1

    # Under --output-format stream-json the answer is the result event's
    # `response`; a stream that cannot be parsed falls back to the raw stdout
    # rather than losing the answer.
    event_stream = _parse_review_stream(stdout_text)
    if event_stream is not None and event_stream.response is not None:
        advice = event_stream.response
    else:
        advice = stdout_text

    if not advice.strip():
        print("error: agy bound the \"{}\" agent but returned no advice.".format(_AGY_AGENT_NAME),
              file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps({"agent": _AGY_AGENT_NAME, "advice": advice.rstrip()}))
    else:
        print(advice.rstrip())
    return 0
