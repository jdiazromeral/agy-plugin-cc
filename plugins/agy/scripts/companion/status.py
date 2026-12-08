"""companion.status — the `status` subcommand: reads the current repo's
**state dir** and renders a compact table of active/recent **job**s.

With `agy` spawned detached and no babysitter process, a **job**'s exit code
is never captured by any later Claude Code turn. Status is derived from two
independent sources, each re-read fresh on every call:

  - the raw `--log-file` text, checked ONLY for the **silent fallback**
    trace line, which always wins over everything else (per AGENTS.md's
    "Never trust an agy run that silently fell back") — a job that fell
    back never produced a real result, no matter what its **event stream**
    later shows. The stream carries no agent field, so this one check must
    keep reading the log.
  - otherwise, the job's `output_file`, parsed as an **event stream**
    (`companion.stream_events.parse_event_stream`): a **result event**
    with `status == "SUCCESS"` means completed; a **result event** present
    with any other `status` means bound but crashed (no specific failure
    string is special-cased — no real crash value has ever been observed
    live); no **result event** at all — absent, partial, or unparseable
    `output_file` content, or a job simply still running — means running,
    deliberately. That last case is ambiguous on purpose: "crashed with no
    trace", "killed", and "genuinely still running" all look identical
    here, and the **stall** detection is what tells them apart, built on
    top of this same signal.

`build_job_row`'s `stall` field is that detection: a `status == running`
job with no sign of life (`output_file`'s own mtime, the same proxy
`elapsed` already applies to `log_file`) for longer than
`_STALL_THRESHOLD_SECONDS` is reported stalled — a decoration layered on
top of `status`, never a new status of its own, since there is still no
exit code to consult and a "stalled" job may yet resume. `usage` surfaces
the **result event**'s token counts once one has landed; both are `None`
until their respective condition holds, never a fabricated zero or false.

`build_job_row` also derives `orphan` on the same read pass, the same
discipline applied one step further: a `STATUS_RUNNING` job whose recorded
`session_id` differs from the current session (`SESSION_ID_ENV`) AND whose
recorded `pid` independently probes alive (`_pid_is_alive`) is an
**orphan** (see `.looper/knowledge/glossary.md`'s `modernize-127` entry) —
its launching session ended, but nothing told its process to stop, which
is exactly what a `--background` job's workspace-under-the-state-dir
promise means (see `companion.state.resolve_job_workspace`). The session
mismatch alone proves nothing (a job whose process already exited is a
**zombie job**, not an orphan) — `_pid_is_alive` is the required,
independent confirmation, never skipped. `SessionEnd`
(`hooks/session_end.py`) used to "clean up" exactly this condition by
killing the process and lying about it; it now writes nothing, so this is
the only place `orphan` is derived, always freshly, never stored.
`run()` keeps an orphan visible in the default, session-scoped view (never
requiring `--all-sessions`) — see `_scope_to_session`.

Reads only; never writes state, never touches `agy` or spawns anything.
"""
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from companion import repo as repo_arg
from companion import state
from companion.agy_log import FALLBACK_RE, find_conversation
from companion.git import GitTargetError, ensure_git_repository
from companion.stream_events import parse_event_stream

HELP = "Show active and recent agy jobs for this repo, derived from their persistent logs."

# Self-declaring marker read by tools/lint.py's model-invocation check —
# read-only, never writes to the reviewed repo, so no command reaching it
# is required to declare disable-model-invocation.
DANGEROUS = False

STATUS_RUNNING = "running"
STATUS_COMPLETED = "completed"
STATUS_ERROR = "error"
STATUS_SILENT_FALLBACK = "error: silent fallback"
STATUS_CRASHED = "error: bound but crashed"
STATUS_CONVERSATION_NOT_FOUND = "error: conversation not found"
STATUS_EXITED_WITHOUT_RESULT = "error: exited without result"

CONVERSATION_NOT_FOUND_LOG_RE = re.compile(r'Print mode: conversation "[^"]+" not found')
# A stored-only terminal status /agy:cancel writes (see companion.cancel).
# The log format has no way to express "cancelled" — there is no babysitter
# process to write anything to it after the signal is sent — so a stored
# `cancelled` status must be trusted rather than re-derived. Generalized by
# `_is_stored_terminal_status` below to every **terminal status** the
# glossary names, not just this one.
STATUS_CANCELLED = "cancelled"

# The glossary-anchored **terminal status** set — completed,
# cancelled, or the bare `error` a foreground delegate stores on a nonzero
# exit (delegate.py). `error:` VARIANTS (STATUS_SILENT_FALLBACK,
# STATUS_CRASHED, and any future one) are matched by prefix in
# `_is_stored_terminal_status`, not listed here, since new variants must not
# require touching this set. Deliberately NOT "anything that is not
# running" — a stored `queued` (a status this codebase never itself writes,
# but must not be trusted as terminal either) still falls through to
# derivation; see test_missing_log_file_and_no_output_file_reads_as_running_not_a_crash
# in tests/test_status.py.
_STORED_TERMINAL_STATUSES = (STATUS_COMPLETED, STATUS_CANCELLED, STATUS_ERROR)


def _is_stored_terminal_status(stored_status):
    """True if `stored_status` (a job record's raw `status` field, BEFORE
    any re-derivation) is one of the glossary's **terminal status** values:
    `completed`, `cancelled`, or an `error`/`error: ...` variant. Anything
    else — `running`, `queued`, or any other value — is not trusted and
    must be re-derived by `derive_status`. See `build_job_row`."""
    if stored_status in _STORED_TERMINAL_STATUSES:
        return True
    return isinstance(stored_status, str) and stored_status.startswith("error:")


# The same session-scoping env var review.py tags a background
# job with (see companion.state.SESSION_ID_ENV's docstring for why it lives
# there). When absent (or the user passes --all-sessions), status shows
# every job for the repo rather than crashing or silently showing nothing.
SESSION_ID_ENV = state.SESSION_ID_ENV

# The rendered notice for the **degraded** case: no `SESSION_ID_ENV` in the
# environment and no `--all-sessions` asked for. `_scope_to_session`
# short-circuits to "every row, unfiltered" on a falsy session id, which is
# byte-identical to what a deliberate `--all-sessions` produces — so without
# this line the reader cannot tell "you asked for every session" from "we do
# not know your session and are showing you everyone's jobs anyway". It is
# rendered above BOTH the table and the zero-row message (a bare "No agy
# jobs" line otherwise reads as "nothing is running" to a user who has no
# idea the scope silently widened). Rendered output only: `--json` is a
# machine surface and stays a bare array.
MISSING_SESSION_NOTICE = (
    "note: {} is unset, so this Claude Code session could not be identified "
    "— showing jobs from every session in this repo, not just this one. The "
    "SessionStart hook exports it; see AGENTS.md's settled findings."
).format(SESSION_ID_ENV)

_LOG_TAIL_MAX_CHARS = 80

# A starting-point ceiling, not a measured one — no telemetry exists yet on
# real **step update** cadence. 10 minutes is chosen to be well past any
# single review/delegate turn seen in this repo's fixtures (the real captured
# run in tests/fixtures/stream_events/ finishes in ~3s) while staying short
# enough to be useful; move it if live jobs
# prove it too tight (flags healthy-but-slow runs) or too loose (leaves a
# genuinely stuck job unreported for too long).
_STALL_THRESHOLD_SECONDS = 10 * 60


def add_arguments(parser):
    repo_arg.add_repo_argument(parser)
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit a machine-readable JSON array instead of the table.",
    )
    parser.add_argument(
        "--all-sessions",
        action="store_true",
        help="Show jobs from every Claude session, not just the current one.",
    )


def run(args):
    try:
        repo_root = ensure_git_repository(repo_arg.resolve_repo(args))
    except GitTargetError as exc:
        print("error: {}".format(exc), file=sys.stderr)
        return 1

    jobs = state.list_jobs(repo_root)
    current_session_id = os.environ.get(SESSION_ID_ENV)
    rows = [build_job_row(job, current_session_id=current_session_id) for job in jobs]
    session_filter = None if args.all_sessions else current_session_id
    scoped = _scope_to_session(jobs, rows, session_filter)
    # Not `not session_filter`: --all-sessions widening the scope on purpose
    # is not degraded, it is what the user asked for.
    session_unknown = not current_session_id and not args.all_sessions

    if args.json:
        print(json.dumps(scoped))
    else:
        print(
            render_status_table(
                scoped,
                session_scoped=bool(session_filter),
                session_unknown=session_unknown,
            )
        )
    return 0


def _scope_to_session(jobs, rows, session_id):
    """Pair each of `jobs` with its already-built `rows` entry (same order,
    same length — both come from one `[... for job in jobs]` pass in
    `run()`) and keep it if either the job belongs to `session_id` (the
    ordinary case) or the row derived as an **orphan**. An orphan belonging
    to a different, or no longer active, session must be visible in the
    default session-scoped view without `--all-sessions` — that is the
    whole reason `/agy:status` derives it at all."""
    if not session_id:
        return rows
    return [
        row
        for job, row in zip(jobs, rows)
        if job.get("session_id") == session_id or row.get("orphan")
    ]


# --- log/event-stream -> status derivation -----------------------------------


def _parse_event_stream(text):
    """Parse `text` (a job's `output_file` bytes) as an **event stream**,
    degrading to `None` on any parse failure rather than raising. Empty
    output (nothing captured yet), a partial capture (a still-running or
    killed job), and legacy/malformed content are all treated the same way:
    "no result event yet" — the identical signal a stream that simply
    hasn't reached one produces. Imported into companion.result for the
    harvest fallback (mirrors delegate.py/review.py importing
    companion.launch._spawn_detached across companion modules)."""
    if not text:
        return None
    try:
        return parse_event_stream(text)
    except Exception:
        # Parse_event_stream raises json.JSONDecodeError on
        # malformed NDJSON, and can raise AttributeError/TypeError when a
        # line decodes to a valid-but-non-object JSON value (e.g. a bare
        # string or array, so `.get` fails). Every one of those is "not a
        # usable event stream yet", never a /agy:status crash — see the
        # acceptance criteria's "never raises on empty, partial, or
        # unparseable content."
        return None


def derive_status(log_text, event_stream=None):
    """Derive a **job**'s live status from the raw `--log-file` text (used
    ONLY for the **silent fallback** check) plus its parsed **event stream**
    (or `None` if no **result event** has landed yet). Order matters — see
    the module docstring:

      1. `FALLBACK_RE` match on the log always wins — a job that silently
         fell back never produced a real result, no matter what the event
         stream shows.
      2. `event_stream.status == "SUCCESS"` -> completed.
      3. `event_stream.status` present and not `"SUCCESS"` -> crashed,
         treated generically ("present and not SUCCESS") — no specific
         failure string is special-cased.
      4. Otherwise (`event_stream` is `None`, or its `.status` is `None`)
         -> running, explicitly. This deliberately conflates "crashed with
         no trace", "killed", and "still running" — there is no exit code
         to distinguish them here. Never default this case to completed or
         crashed; the **stall** detection builds on top of this same
         ambiguity.
    """
    if FALLBACK_RE.search(log_text):
        return STATUS_SILENT_FALLBACK
    if CONVERSATION_NOT_FOUND_LOG_RE.search(log_text):
        return STATUS_CONVERSATION_NOT_FOUND
    result_status = event_stream.status if event_stream is not None else None
    if result_status == "SUCCESS":
        return STATUS_COMPLETED
    if result_status is not None:
        return STATUS_CRASHED
    return STATUS_RUNNING


_UNSET = object()


def _pid_is_alive(pid):
    """Signal-0 liveness probe, mirroring `companion.cancel._is_alive`
    exactly (EPERM counts as alive: exists, just not ours to signal). Not
    imported from there: `cancel.py` imports THIS module
    (`from companion.status import ... build_job_row`), so importing back
    would be circular — see AGENTS.md's leaf-module layering note. This
    probe is small enough that duplicating it here is cheaper than
    promoting it to a shared leaf module for one caller on each side."""
    if not isinstance(pid, int):
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _is_orphan(job, status_value, current_session_id):
    """True if `job` is an **orphan**: its session has ended while its
    process is still alive. Three gates, all required:

      1. `status_value` must be STATUS_RUNNING — a terminal job's process
         is not "still alive" in any sense this function can observe
         (mirrors `_compute_stall`'s identical STATUS_RUNNING gate).
      2. `job`'s own `session_id` must be set AND differ from
         `current_session_id` — a job with no recorded session, or one
         that matches the session reading status right now, has no other
         session to have ended.
      3. Per the glossary ("never assumed from the session's absence"),
         `_pid_is_alive` must independently confirm the recorded pid is
         still alive. A session mismatch alone proves nothing — the
         process could equally have already exited (a **zombie job**, not
         an orphan)."""
    if status_value != STATUS_RUNNING:
        return False
    job_session_id = job.get("session_id")
    if not job_session_id or job_session_id == current_session_id:
        return False
    return _pid_is_alive(job.get("pid"))


def build_job_row(job, now=None, current_session_id=_UNSET):
    """Build one **status** table row for `job` (a state.py job record),
    re-reading its `--log-file` and `output_file` fresh every call — except
    that a stored **terminal status** (`_is_stored_terminal_status`:
    `completed`, `cancelled`, or an `error`/`error: ...` variant) is
    authoritative and short-circuits derivation entirely. No code path stores a
    terminal status without having established it (delegate.py's fresh and
    resume-bound launches only store `completed`/`error` after the process
    has actually exited; cancel.py only stores `cancelled` after confirming
    the process is gone), so trusting it here does not weaken AGENTS.md's
    "never trust an agy run that silently fell back" guard — that guard is
    about NOT storing a terminal status on a silent fallback in the first
    place, which delegate.py already does not do. A stored `running` (or
    any other non-terminal value, e.g. `queued`) is never trusted this way
    — it is always re-derived. Never raises on empty, partial, or
    unparseable `output_file` content — see `_parse_event_stream`.

    Three additional keys are decorations on top of `status`, never a
    status transition of their own (see `_compute_stall`'s docstring and
    STATUS_RUNNING's meaning, unchanged by any of them): `stall` (a
    formatted duration, or `None` when not running or not stalled), `usage`
    (the **result event**'s raw token-count dict, or `None` before one has
    landed — never synthesized zeros), and `orphan` (a bool; see
    `_is_orphan`). `current_session_id` defaults to reading `SESSION_ID_ENV`
    fresh (the same source `run()` uses for scoping) so most callers never
    pass it explicitly; tests pass it directly instead of mutating the
    environment, the same pattern `now` already uses for the clock."""
    if current_session_id is _UNSET:
        current_session_id = os.environ.get(SESSION_ID_ENV)
    log_file = job.get("log_file")
    output_file = job.get("output_file")
    log_text = state.read_file_safe(log_file)
    event_stream = _parse_event_stream(state.read_file_safe(output_file))
    stored_status = job.get("status")
    if _is_stored_terminal_status(stored_status):
        status_value = stored_status
    else:
        status_value = derive_status(log_text, event_stream)
        if status_value == STATUS_RUNNING:
            pid = job.get("pid")
            if isinstance(pid, int) and not isinstance(pid, bool) and not _pid_is_alive(pid):
                status_value = STATUS_EXITED_WITHOUT_RESULT
    conversation = find_conversation(log_text) or job.get("conversation")
    elapsed = _format_elapsed(job, status_value, log_file, now=now)
    usage = event_stream.usage if event_stream is not None else None
    return {
        "id": job.get("id"),
        "kind": job.get("kind"),
        "status": status_value,
        "conversation": conversation,
        "elapsed": elapsed,
        "stall": _compute_stall(job, status_value, output_file, now=now),
        "usage": usage,
        "log_tail": _log_tail(log_text),
        "orphan": _is_orphan(job, status_value, current_session_id),
    }


def _parse_iso(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _log_end_time(log_file):
    if not log_file:
        return None
    try:
        mtime = os.path.getmtime(log_file)
    except OSError:
        return None
    return datetime.fromtimestamp(mtime, tz=timezone.utc)


def _format_elapsed(job, status_value, log_file, now=None):
    start = _parse_iso(job.get("created_at"))
    if start is None:
        return None
    if status_value == STATUS_RUNNING:
        end = now or datetime.now(timezone.utc)
    else:
        end = _log_end_time(log_file) or _parse_iso(job.get("updated_at")) or (now or datetime.now(timezone.utc))
    total_seconds = max(0, int((end - start).total_seconds()))
    return _format_duration(total_seconds)


def _output_file_mtime(output_file):
    """The wall-clock time `output_file` was last written to, read via
    mtime — mirrors `_log_end_time`'s identical use of `os.path.getmtime`
    for `log_file`/`elapsed`. This is a PROXY for "time of the last **step
    update**", not a real per-event timestamp: the **event stream** carries
    none (see the module docstring). `agy` appends each
    NDJSON line to `output_file` as it is produced, so the file's mtime is
    the wall-clock time the most recent line — step update or otherwise —
    was written. Returns `None` if `output_file` is unset or has no mtime
    yet (not created, or created but not yet written to)."""
    if not output_file:
        return None
    try:
        mtime = os.path.getmtime(output_file)
    except OSError:
        return None
    return datetime.fromtimestamp(mtime, tz=timezone.utc)


def _compute_stall(job, status_value, output_file, now=None):
    """`None` unless `status_value` is STATUS_RUNNING and the time since the
    last sign of life exceeds `_STALL_THRESHOLD_SECONDS` — never a status
    transition of its own (STATUS_RUNNING is untouched either way; `cancel`
    and `result` must still be able to find a stalled job by its `status`).

    "Last sign of life" is `_output_file_mtime`'s **step update** arrival
    proxy, falling back to the job's `created_at` when `output_file` has no
    mtime yet — mirroring `_format_elapsed`'s own fallback chain (a job
    that hasn't written any output at all is, at best, only as fresh as
    when it was created). Returns a `_format_duration`-formatted string
    ("how long since the last sign of life"), never a boolean — a caller
    must not be able to mistake "stalled" for a simple flag."""
    if status_value != STATUS_RUNNING:
        return None
    last_activity = _output_file_mtime(output_file) or _parse_iso(job.get("created_at"))
    if last_activity is None:
        return None
    current = now or datetime.now(timezone.utc)
    idle_seconds = max(0, int((current - last_activity).total_seconds()))
    if idle_seconds <= _STALL_THRESHOLD_SECONDS:
        return None
    return _format_duration(idle_seconds)


def _format_duration(total_seconds):
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return "{}h {}m".format(hours, minutes)
    if minutes:
        return "{}m {}s".format(minutes, seconds)
    return "{}s".format(seconds)


def _log_tail(log_text, max_chars=_LOG_TAIL_MAX_CHARS):
    lines = [line.strip() for line in log_text.splitlines() if line.strip()]
    if not lines:
        return ""
    tail = lines[-1]
    if len(tail) > max_chars:
        tail = tail[: max_chars - 1] + "\u2026"
    return tail


# --- rendering ---------------------------------------------------------------


def render_status_table(rows, session_scoped=False, session_unknown=False):
    """Render `rows` as the markdown table (or the zero-row message).

    `session_unknown` is the **degraded** case — `SESSION_ID_ENV` absent
    while the caller did NOT ask for `--all-sessions` — and prefixes
    MISSING_SESSION_NOTICE to whichever of the two renderings applies, so
    the widened scope is visible to a human reading the output rather than
    only to code inspecting a flag. `session_scoped` and `session_unknown`
    are never both true: `run()` derives the first from a session filter
    that exists and the second from one that does not."""
    if not rows:
        scope_note = " for the current session" if session_scoped else ""
        message = "No agy jobs{} in this repo yet.".format(scope_note)
        return _with_missing_session_notice(message, session_unknown)

    lines = [
        "| Job | Kind | Status | Conversation | Elapsed | Stall | Usage | Log tail | Orphan |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for row in rows:
        lines.append(
            "| {} | {} | {} | {} | {} | {} | {} | {} | {} |".format(
                row["id"] or "",
                row["kind"] or "",
                row["status"],
                row["conversation"] or "(none yet)",
                row["elapsed"] or "",
                _format_stall(row["status"], row.get("stall")),
                _format_usage(row.get("usage")),
                _escape_cell(row["log_tail"]),
                _format_orphan(row.get("orphan")),
            )
        )
    return _with_missing_session_notice("\n".join(lines), session_unknown)


def _with_missing_session_notice(rendered, session_unknown):
    """MISSING_SESSION_NOTICE above `rendered`, blank line between, when
    `session_unknown`; `rendered` untouched otherwise."""
    if not session_unknown:
        return rendered
    return "{}\n\n{}".format(MISSING_SESSION_NOTICE, rendered)


def _format_stall(status_value, stall):
    """Stall-column placeholder for a falsy `stall`. `_compute_stall`
    returns `None` in two structurally different situations that must not
    look the same to a reader: a `STATUS_RUNNING` **job** with no **step
    update** silence long enough to count as a **stall** yet (still being
    monitored — `"(none yet)"`), versus a terminal **job**, for which a
    **stall** is impossible by definition (no ongoing step updates to go
    silent) — rendered as `"n/a (terminal)"` instead."""
    if stall:
        return stall
    if status_value == STATUS_RUNNING:
        return "(none yet)"
    return "n/a (terminal)"


def _format_usage(usage):
    """Compact one-line rendering of a **result event**'s `usage` dict —
    `None` (no result event yet, i.e. a still-running job) renders as the
    same `"(none yet)"` placeholder `render_status_table` already uses for
    a missing conversation, not a blank cell and not zeros."""
    if not usage:
        return "(none yet)"
    return "in:{} out:{} think:{} cache:{} total:{}".format(
        usage.get("input_tokens", 0),
        usage.get("output_tokens", 0),
        usage.get("thinking_tokens", 0),
        usage.get("cache_read_tokens", 0),
        usage.get("total_tokens", 0),
    )


def _format_orphan(is_orphan):
    """Orphan-column rendering: the literal word **orphan** (the glossary's
    exact term) when true, blank otherwise — never `"(none yet)"`. That
    placeholder means "no signal has landed yet for a still-open question"
    (conversation/stall/usage); a non-orphan job is not an open question,
    it is simply not orphaned."""
    return "orphan" if is_orphan else ""


def _escape_cell(value):
    return str(value).replace("|", "\\|").replace("\n", " ")
