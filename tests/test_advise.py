"""Behavior tests for `/agy:advise`: a second-opinion command that sends ONE
plugin-authored brief (read from stdin) to the `agy-advisor` agent and prints
its free-text answer verbatim.

What these tests pin down, and why:

- The brief reaches agy verbatim and nothing else does: no repo is attached
  (`--add-dir`) and the command works outside a git repo. The brief is the
  only thing that leaves the machine, so `--dry-run` must show exactly it.
- A silent fallback or unconfirmed bind is an error, never "advice": a
  default-agent answer dressed up as a second opinion is the silently-wrong
  case AGENTS.md forbids.
- An empty or oversized brief never launches agy.
- The answer is free text. It is printed as-is, not run through the review
  renderer.

Driven through the companion as a subprocess against the fake `agy`, plus
direct unit tests on the launch arguments. The real agy binary is never
reachable from any test in this file.
"""
import contextlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
COMPANION = REPO_ROOT / "plugins" / "agy" / "scripts" / "agy_companion.py"
FAKE_AGY_SOURCE = Path(__file__).resolve().parent / "fake_agy.py"
AGENT_MD = REPO_ROOT / "plugins" / "agy" / "agy-agents" / "agy-advisor" / "agent.md"
COMMAND_MD = REPO_ROOT / "plugins" / "agy" / "commands" / "advise.md"

sys.path.insert(0, str(REPO_ROOT / "plugins" / "agy" / "scripts"))
from companion import advise  # noqa: E402

_PYTHON_DIR = str(Path(sys.executable).resolve().parent)

FRONTMATTER_RE = re.compile(r"\A---\n(.*?)\n---\n", re.DOTALL)

BRIEF = (
    "Goal: add a read-only second-opinion command.\n"
    "Plan: reuse the review launch path.\n"
    "Question: is `$HOME` handling in the heredoc safe? \"quotes\" and 'single'\n"
)
ADVICE = "Disagree: drop the repo attachment.\nWhat would change my mind: a measured need.\n"


def _install_fake_agy(bin_dir):
    body = FAKE_AGY_SOURCE.read_text(encoding="utf-8")
    lines = body.splitlines(keepends=True)
    if lines and lines[0].startswith("#!"):
        lines = lines[1:]
    dest = bin_dir / "agy"
    dest.write_text("#!{}\n".format(sys.executable) + "".join(lines), encoding="utf-8")
    dest.chmod(dest.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return dest


def _run_companion(args, stdin_text, tmp, behavior=None, advice=None, with_fake_agy=True):
    """Run `agy_companion.py advise ...` from a directory that is NOT a git
    repo, feeding `stdin_text` on stdin."""
    bin_dir = Path(tmp) / "bin"
    bin_dir.mkdir()
    if with_fake_agy:
        _install_fake_agy(bin_dir)
    work = Path(tmp) / "not-a-repo"
    work.mkdir()
    env = dict(os.environ)
    env["PATH"] = os.pathsep.join([str(bin_dir), _PYTHON_DIR])
    if behavior:
        env["FAKE_AGY_BEHAVIOR"] = behavior
    if advice is not None:
        advice_path = Path(tmp) / "advice.txt"
        advice_path.write_text(advice, encoding="utf-8")
        env["FAKE_AGY_STDOUT_PATH"] = str(advice_path)
    return subprocess.run(
        [sys.executable, str(COMPANION), "advise"] + list(args),
        cwd=str(work),
        env=env,
        input=stdin_text,
        capture_output=True,
        text=True,
        timeout=20,
    )


class DryRunShowsExactlyWhatLeavesTheMachineTest(unittest.TestCase):
    def test_prompt_contains_the_brief_verbatim_and_runs_outside_a_git_repo_without_agy(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = _run_companion(
                ["--dry-run", "--json"], BRIEF, tmp, with_fake_agy=False
            )

        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertIn(BRIEF.strip(), payload["prompt"])
        self.assertEqual(payload["brief_bytes"], len(BRIEF.encode("utf-8")))


class BriefValidationTest(unittest.TestCase):
    def _assert_rejected_before_launch(self, stdin_text, expected_in_stderr):
        with tempfile.TemporaryDirectory() as tmp:
            # No agy on PATH: if validation did not stop the run first, the
            # error would be "agy is not installed", not the one asserted.
            result = _run_companion([], stdin_text, tmp, with_fake_agy=False)

        self.assertEqual(result.returncode, 1)
        self.assertIn(expected_in_stderr, result.stderr.lower())
        self.assertNotIn("not installed", result.stderr.lower())
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_empty_brief_is_rejected(self):
        self._assert_rejected_before_launch("", "empty")

    def test_whitespace_only_brief_is_rejected(self):
        self._assert_rejected_before_launch("  \n\t\n", "empty")

    def test_oversized_brief_is_rejected_and_names_the_limit(self):
        too_big = "x" * (advise.MAX_BRIEF_BYTES + 1)
        self._assert_rejected_before_launch(too_big, str(advise.MAX_BRIEF_BYTES))

    def test_brief_at_the_limit_is_accepted(self):
        exactly = "x" * advise.MAX_BRIEF_BYTES
        with tempfile.TemporaryDirectory() as tmp:
            result = _run_companion(["--dry-run", "--json"], exactly, tmp, with_fake_agy=False)

        self.assertEqual(result.returncode, 0, result.stderr)


class LiveAdviceTest(unittest.TestCase):
    def test_advice_is_printed_verbatim_not_rendered_as_a_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = _run_companion([], BRIEF, tmp, advice=ADVICE)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), ADVICE.strip())
        # The review renderer's vocabulary must be absent: this is free text.
        self.assertNotIn("[P", result.stdout)
        self.assertNotIn("Verdict", result.stdout)

    def test_live_json_flag_emits_valid_json_with_agent_and_advice(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = _run_companion(["--json"], BRIEF, tmp, advice=ADVICE)

        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload, {
            "agent": "agy-advisor",
            "advice": ADVICE.rstrip(),
        })

    def test_silent_fallback_is_an_error_naming_the_advisor_and_renders_no_advice(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = _run_companion(
                [], BRIEF, tmp, behavior="review_silent_fallback", advice=ADVICE
            )

        self.assertEqual(result.returncode, 1)
        self.assertIn("fallback", result.stderr.lower())
        self.assertIn("agy-advisor", result.stderr)
        self.assertNotIn("Disagree", result.stdout)
        self.assertNotIn("default agent output", result.stdout)

    def test_unconfirmed_bind_is_an_error_and_renders_no_advice(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = _run_companion(
                [], BRIEF, tmp, behavior="review_unknown_bind", advice=ADVICE
            )

        self.assertEqual(result.returncode, 1)
        self.assertIn("unconfirmed", result.stderr.lower())
        self.assertEqual(result.stdout, "")

    def test_agy_exiting_nonzero_after_binding_is_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = _run_companion([], BRIEF, tmp, behavior="review_bound_crashed")

        self.assertEqual(result.returncode, 1)
        self.assertIn("exited", result.stderr)
        self.assertEqual(result.stdout, "")


class LaunchArgumentsTest(unittest.TestCase):
    """Unit-level: what `advise.run` hands the shared launch primitive."""

    def _args(self, **overrides):
        base = dict(dry_run=False, json=False, timeout=None, model=None, effort=None)
        base.update(overrides)
        return SimpleNamespace(**base)

    def test_launch_binds_the_advisor_agent_and_attaches_no_repo(self):
        launch = mock.Mock(return_value=("bound", "proof", 0, b"advice", b""))
        with mock.patch.object(advise, "_launch_agy", launch), \
                mock.patch.object(advise.sys, "stdin", mock.Mock(read=lambda: BRIEF, isatty=lambda: False)):
            with contextlib.redirect_stdout(io.StringIO()):
                rc = advise.run(self._args(model="m1", effort="high", timeout=42))

        self.assertEqual(rc, 0)
        (repo_root, prompt), kwargs = launch.call_args
        self.assertIsNone(repo_root)
        self.assertIn(BRIEF.strip(), prompt)
        self.assertEqual(kwargs["agent_name"], "agy-advisor")
        self.assertEqual(kwargs["model"], "m1")
        self.assertEqual(kwargs["effort"], "high")
        self.assertEqual(kwargs["timeout"], 42)

    def test_a_brief_starting_with_a_slash_is_still_sent_as_literal_text(self):
        # `review._agy_command` always passes --disable-slash-commands; the
        # advisor prompt must not be able to bypass it by what it starts with.
        from companion import review

        launch = mock.Mock(return_value=("bound", "proof", 0, b"advice", b""))
        with mock.patch.object(advise, "_launch_agy", launch), \
                mock.patch.object(advise.sys, "stdin", mock.Mock(read=lambda: "/model\n", isatty=lambda: False)):
            with contextlib.redirect_stdout(io.StringIO()):
                advise.run(self._args())

        prompt = launch.call_args[0][1]
        cmd = review._agy_command(prompt, "/tmp/agy.log", agent_name="agy-advisor", add_dir=None)
        self.assertIn("--disable-slash-commands", cmd)
        self.assertNotIn("--add-dir", cmd)
        self.assertFalse(prompt.startswith("/"))


SKILL_MD = REPO_ROOT / "plugins" / "agy" / "skills" / "agy-result-handling" / "SKILL.md"


class AdviceHandlingRulesTest(unittest.TestCase):
    """The skill's review rules ("verbatim", "STOP and ask before touching a
    file") do not fit advice Claude is meant to weigh, so advise gets its own
    section, and the review rules must not be loosened to make room."""

    def test_skill_says_advice_is_a_second_opinion_that_is_weighed_and_disagreements_surfaced(self):
        text = SKILL_MD.read_text(encoding="utf-8")
        self.assertIn("/agy:advise", text)
        lowered = text.lower()
        self.assertIn("second opinion", lowered)
        self.assertIn("disagree", lowered)
        self.assertIn("whether the advice changed", lowered)

    def test_review_guard_against_auto_applying_fixes_is_untouched(self):
        text = SKILL_MD.read_text(encoding="utf-8")
        self.assertIn("Auto-applying fixes from a review is strictly forbidden", text)


class SurfaceFilesTest(unittest.TestCase):
    def _frontmatter(self, path):
        match = FRONTMATTER_RE.match(path.read_text(encoding="utf-8"))
        self.assertIsNotNone(match, "{} has no frontmatter".format(path))
        return match.group(1)

    def test_advisor_agent_has_no_tools_and_cannot_be_mistaken_for_a_claude_subagent(self):
        self.assertTrue(AGENT_MD.is_file(), "missing {}".format(AGENT_MD))
        frontmatter = self._frontmatter(AGENT_MD)
        self.assertIn("name: agy-advisor", frontmatter)
        self.assertIn("tools: []", frontmatter)
        self.assertIn("excludeDefaultComponents: true", frontmatter)
        description = re.search(r"^description: (.*)$", frontmatter, re.MULTILINE).group(1)
        # Claude Code registers every agents/*/agent.md as a subagent. A
        # Claude-written "Gemini advice" is the silently-wrong case, so the
        # description must steer Claude away from spawning it.
        self.assertTrue(description.startswith("Internal"), description)
        self.assertIn("/agy:advise", description)

    def test_command_doc_is_model_invocable_pipes_the_brief_by_stdin_and_forbids_personal_data(self):
        self.assertTrue(COMMAND_MD.is_file(), "missing {}".format(COMMAND_MD))
        text = COMMAND_MD.read_text(encoding="utf-8")
        frontmatter = self._frontmatter(COMMAND_MD)
        self.assertNotIn("disable-model-invocation", frontmatter)
        self.assertIn("Bash(python3:*)", frontmatter)
        # The brief must never ride through an unquoted $ARGUMENTS.
        self.assertIn("<<'BRIEF'", text)
        self.assertNotIn("advise $ARGUMENTS", text)
        # ...but the user's own words must still reach Claude as context.
        self.assertIn("Raw user request", text)
        self.assertIn("\n$ARGUMENTS\n", text)
        for required in ("Goal", "Plan", "Constraints", "Already verified"):
            self.assertIn(required, text)
        lowered = text.lower()
        for forbidden_topic in ("secrets", "email", "memory"):
            self.assertIn(forbidden_topic, lowered)

    def test_advise_is_registered_and_not_marked_dangerous(self):
        help_text = subprocess.run(
            [sys.executable, str(COMPANION), "--help"],
            capture_output=True, text=True, timeout=10,
        ).stdout
        self.assertIn("advise", help_text)
        self.assertFalse(advise.DANGEROUS)


if __name__ == "__main__":
    unittest.main()
