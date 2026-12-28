#!/usr/bin/env python3
"""Stop hook: optional stop-time review gate for agy companion.

Runs a fast, hermetic, read-only agy check on Claude Code's turn
modifications before Claude Code stops or yields control.

Safety invariants (non-negotiable):
1. Continuation check first: if input indicates stop_hook_active or
   continuation_active, exits 0 immediately before any git or disk I/O.
2. Strictly opt-in: default disabled; if disabled, exits 0 with ALLOW in <2ms
   using pure-Python repo root detection with zero subprocesses.
3. Circuit breaker: max 1 block per session turn sequence to avoid infinite loops.
4. Dirty check: exits 0 immediately if working tree has no uncommitted changes.
5. Fast sandboxed parameterization: uses --effort low --print-timeout 15s
   --sandbox --disable-slash-commands (plus optional --model when configured),
   splicing the working-tree diff, untracked files included, directly into
   the prompt.
6. Fail-open: on timeout, crash, or unexpected output, emits ALLOW with a warning to stderr.
"""
import fnmatch
import json
import os
import re
import subprocess
import sys
from pathlib import Path

# Insert companion scripts directory to sys.path
_SCRIPTS_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_SCRIPTS_DIR))

from companion import agent_workspace, state  # noqa: E402
from companion.agent_workspace import AgentWorkspaceError  # noqa: E402

_STOP_GATE_AGENT_NAME = "agy-stop-gate"
_PROMPT_TEMPLATE_PATH = _SCRIPTS_DIR.parent / "prompts" / "stop-review-gate.md"
_MAX_DIFF_BYTES = 32768
_MARKER_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")
# Untracked files nobody has decided to share yet: named in the prompt, but
# their content never leaves the machine. Matched against every path component.
_SECRET_NAMES = (
    ".env*", "*.env", "*.pem", "*.key", "*.p12", "*.pfx", "*.jks", "*.keystore",
    "id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*", ".ssh", ".aws", ".gnupg",
    ".npmrc", ".netrc", ".pypirc", ".pgpass", ".git-credentials", "*.tfvars", "*.tfstate*",
    "*secret*", "*credential*", "*password*",
)
# Our own companion's delegate command, as run by /agy:delegate.
_DELEGATE_RE = re.compile(r"agy_companion\.py[\"']?\s+delegate\b")


def _emit_decision(decision, reason=None):
    # Claude Code's Stop-hook schema only accepts "approve" | "block" in the
    # top-level `decision` field. Internally we say "allow"; translate here.
    if decision == "allow":
        decision = "approve"
    payload = {"decision": decision}
    if reason:
        payload["reason"] = reason
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()


def _find_git_root(cwd):
    """Walk resolved `cwd` and its parents looking for a `.git` file or dir."""
    if not cwd:
        return None
    try:
        path = Path(cwd).resolve()
    except OSError:
        return None
    if not path.is_dir():
        return None
    for candidate in (path, *path.parents):
        if (candidate / ".git").exists():
            return str(candidate)
    return None


def _is_git_dirty(repo_root):
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(repo_root),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            timeout=5,
        )
        return bool(proc.stdout.strip())
    except Exception:
        return False


def _run_git_diff(repo_root, args):
    return subprocess.run(
        ["git", *args],
        cwd=str(repo_root),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
        timeout=5,
    )


def _untracked_diff(repo_root, max_bytes):
    """Untracked, non-ignored files rendered as new-file diffs, since `git
    diff` never shows them. Stops once `max_bytes` is exceeded; the caller cuts
    the text to size. Secret-looking names, symlinks, and binary files are
    named without their content."""
    try:
        proc = _run_git_diff(repo_root, ["ls-files", "-z", "--others", "--exclude-standard"])
    except (OSError, subprocess.SubprocessError):
        return ""  # keep the tracked diff the caller already has
    if proc.returncode != 0:
        return ""
    parts = []
    size = 0
    for name in filter(None, proc.stdout.split("\0")):
        if size > max_bytes:
            break
        path = Path(repo_root) / name
        body = "(content not shown)"
        secret = any(
            fnmatch.fnmatch(part, pattern)
            for part in name.lower().split("/") for pattern in _SECRET_NAMES
        )
        if path.is_file() and not path.is_symlink() and not secret:
            try:
                with open(str(path), "rb") as f:
                    raw = f.read(max_bytes + 1)
            except OSError:
                raw = b"\0"
            if b"\0" not in raw:
                lines = raw.decode("utf-8", errors="replace").splitlines()
                body = "\n".join("+" + line for line in lines)
        part = "--- /dev/null\n+++ b/{}\n{}\n".format(name, body)
        parts.append(part)
        size += len(part.encode("utf-8"))
    return "".join(parts)


def _collect_working_tree_diff(repo_root):
    """Collect working-tree diff (`git diff HEAD`, falling back to
    `git diff --cached` + `git diff` on an unborn branch) plus untracked files,
    capped at 32768 bytes with a clear truncation marker."""
    try:
        proc = _run_git_diff(repo_root, ["diff", "HEAD"])
        if proc.returncode != 0:
            staged = _run_git_diff(repo_root, ["diff", "--cached"])
            unstaged = _run_git_diff(repo_root, ["diff"])
            if staged.returncode != 0 and unstaged.returncode != 0:
                return ""
            tracked = (staged.stdout or "") + (unstaged.stdout or "")
        else:
            tracked = proc.stdout or ""
        diff_text = tracked + _untracked_diff(repo_root, _MAX_DIFF_BYTES)
    except Exception:
        return ""

    raw_bytes = diff_text.encode("utf-8", errors="replace")
    if len(raw_bytes) <= _MAX_DIFF_BYTES:
        return diff_text
    truncated = raw_bytes[:_MAX_DIFF_BYTES].decode("utf-8", errors="ignore")
    return truncated + "\n... [diff truncated at {} bytes]".format(_MAX_DIFF_BYTES)


def _delegate_is_running(payload):
    """Whether agy is still editing the tree on /agy:delegate's behalf. Claude
    ends its turn while that background task runs, which fires this hook."""
    return any(
        task.get("status") == "running" and _DELEGATE_RE.search(task.get("command") or "")
        for task in payload.get("background_tasks") or []
    )


def _breaker_marker_path(session_id):
    safe = _MARKER_SAFE_RE.sub("-", str(session_id)).strip("-") or "session"
    return state.resolve_state_root() / "stop_gate_{}.marker".format(safe)


def _clear_circuit_breaker(session_id):
    """Remove any pending circuit-breaker marker for `session_id` without
    touching git or repo config."""
    if not session_id:
        return
    try:
        _breaker_marker_path(session_id).unlink()
    except OSError:
        pass


def _check_circuit_breaker(session_id):
    """Returns True if already blocked once in this session turn sequence."""
    if not session_id:
        return False
    marker_file = _breaker_marker_path(session_id)
    if marker_file.exists():
        try:
            marker_file.unlink()
        except OSError:
            pass
        return True
    return False


def _trip_circuit_breaker(session_id):
    if not session_id:
        return
    marker_file = _breaker_marker_path(session_id)
    try:
        marker_file.parent.mkdir(parents=True, exist_ok=True)
        marker_file.write_text("blocked\n", encoding="utf-8")
    except OSError:
        pass


def _load_prompt_template():
    if _PROMPT_TEMPLATE_PATH.is_file():
        return _PROMPT_TEMPLATE_PATH.read_text(encoding="utf-8")
    return (
        "<task>\n"
        "Run a stop-gate review of the previous Claude turn.\n"
        "{{CLAUDE_RESPONSE_BLOCK}}\n"
        "{{DIFF_BLOCK}}\n"
        "</task>"
    )


def run_stop_review(repo_root, input_payload, config=None):
    last_assistant_msg = str(input_payload.get("last_assistant_message") or "").strip()
    claude_block = (
        "Previous Claude response:\n{}".format(last_assistant_msg)
        if last_assistant_msg
        else ""
    )
    diff_text = _collect_working_tree_diff(repo_root).strip()
    diff_block = (
        "Working tree diff:\n```diff\n{}\n```".format(diff_text)
        if diff_text
        else "Working tree diff:\n(no diff)"
    )
    template = _load_prompt_template()
    prompt = (
        template.replace("{{CLAUDE_RESPONSE_BLOCK}}", claude_block)
        .replace("{{DIFF_BLOCK}}", diff_block)
    )

    cmd = [
        "agy",
        "--agent", _STOP_GATE_AGENT_NAME,
        "--effort", "low",
        "--print-timeout", "15s",
        "--sandbox",
        "--disable-slash-commands",
    ]
    model = config.get("stop_review_gate_model") if isinstance(config, dict) else None
    if isinstance(model, str) and model.strip():
        cmd.extend(["--model", model.strip()])
    cmd.extend(["-p", prompt])  # -p takes the next argument as the prompt

    try:
        with agent_workspace.ephemeral(_STOP_GATE_AGENT_NAME, prefix="agy-stop-gate-") as workspace:
            proc = subprocess.run(
                cmd,
                cwd=str(workspace),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                encoding="utf-8",
                timeout=20,
            )
    except AgentWorkspaceError as exc:
        sys.stderr.write("agy stop-time review agent staging error: {}; failing open (ALLOW).\n".format(exc))
        return True, None
    except subprocess.TimeoutExpired:
        sys.stderr.write("agy stop-time review timed out after 20s; failing open (ALLOW).\n")
        return True, None
    except Exception as exc:
        sys.stderr.write("agy stop-time review execution error: {}; failing open (ALLOW).\n".format(exc))
        return True, None

    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip()
        sys.stderr.write("agy stop-time review non-zero exit ({}): {}; failing open (ALLOW).\n".format(proc.returncode, detail))
        return True, None

    output = proc.stdout.strip()
    first_line = output.splitlines()[0].strip() if output else ""

    if first_line.startswith("ALLOW:"):
        return True, None
    if first_line.startswith("BLOCK:"):
        reason = first_line[len("BLOCK:"):].strip() or output
        return False, "agy stop-time review found issues that need fixes: " + reason

    sys.stderr.write("agy stop-time review unexpected output format: {!r}; failing open (ALLOW).\n".format(first_line))
    return True, None


def main():
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
    except Exception:
        payload = {}

    session_id = payload.get("session_id") or os.environ.get(state.SESSION_ID_ENV)

    # 1. Continuation check FIRST (before any git or config I/O). Clear any
    # circuit-breaker marker from the block that triggered this continuation so
    # the next user turn is still reviewed.
    if payload.get("stop_hook_active") or payload.get("continuation_active"):
        _clear_circuit_breaker(session_id)
        _emit_decision("allow")
        return 0

    cwd = payload.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()
    repo_root = _find_git_root(cwd)
    if not repo_root:
        _emit_decision("allow")
        return 0

    # 2. Opt-in check (default: disabled; zero subprocesses)
    config = state.get_config(repo_root)
    if not config.get("stop_review_gate", False):
        _emit_decision("allow")
        return 0

    # The Stop after the delegate finishes reviews its complete change.
    if _delegate_is_running(payload):
        _emit_decision("allow")
        return 0

    # 3. Circuit breaker check (maximum 1 block per turn sequence)
    if _check_circuit_breaker(session_id):
        sys.stderr.write("agy stop-time review: circuit breaker ceiling reached; allowing stop.\n")
        _emit_decision("allow")
        return 0

    # 4. Dirty check
    if not _is_git_dirty(repo_root):
        _emit_decision("allow")
        return 0

    # 5. Run review check
    allow, block_reason = run_stop_review(repo_root, payload, config=config)
    if not allow:
        _trip_circuit_breaker(session_id)
        _emit_decision("block", block_reason)
        return 0

    _emit_decision("allow")
    return 0


if __name__ == "__main__":
    sys.exit(main())
