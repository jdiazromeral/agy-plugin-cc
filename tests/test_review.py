"""Behavior tests for target selection and dry-run sizing in the `review`
subcommand, driven through the companion's public interface: invoke it as a
subprocess with `cwd` set to a throwaway git repository the test creates in a
temp dir, and assert on its stdout / --json output. Never touches this
repository's own git state. The `--dry-run` tests here never invoke the real
agy binary; MissingDryRunTest (the one non-dry-run test in this file)
scopes PATH so it cannot reach a real agy either — see
tests/test_review_live.py for the full foreground live-path coverage.
"""
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
COMPANION = REPO_ROOT / "plugins" / "agy" / "scripts" / "agy_companion.py"
sys.path.insert(0, str(REPO_ROOT / "plugins" / "agy" / "scripts"))

from types import SimpleNamespace

from companion import review  # noqa: E402

# Fixed synthetic identity/dates so commits are reproducible and the
# suite cannot be perturbed by the developer's machine's git config.
_GIT_ENV = {
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
    "GIT_AUTHOR_DATE": "2020-01-01T00:00:00",
    "GIT_COMMITTER_DATE": "2020-01-01T00:00:00",
}


def _repo_env():
    env = dict(os.environ)
    env.update(_GIT_ENV)
    return env


def _git(repo, *args):
    result = subprocess.run(
        ["git"] + list(args),
        cwd=str(repo),
        env=_repo_env(),
        capture_output=True,
        text=True,
        timeout=10,
    )
    if result.returncode != 0:
        raise AssertionError(
            "git {} failed: {}".format(" ".join(args), result.stderr)
        )
    return result.stdout


def _init_repo(tmp, name="repo"):
    repo = Path(tmp) / name
    repo.mkdir(parents=True)
    _git(repo, "init", "--quiet", "--initial-branch=main")
    return repo


def _commit(repo, message="commit"):
    _git(repo, "commit", "--quiet", "-m", message)


def _run_review(repo, extra_args=()):
    return subprocess.run(
        [sys.executable, str(COMPANION), "review", "--dry-run"] + list(extra_args),
        cwd=str(repo),
        env=_repo_env(),
        capture_output=True,
        text=True,
        timeout=10,
    )


class RunLiveReviewDeniedActionsTest(unittest.TestCase):
    """`_run_live_review`'s denied_actions threading, driven directly against
    a hand-built **event stream** combining a schema-valid response with a
    denied_actions entry shaped exactly like the real M5 capture's
    (`{"action": "write_file", "display_name": "WriteToFile"}` — see
    tests/fixtures/denied_actions/PROVENANCE.md). That real capture's own
    response is the empty string, so a --json-path assertion needs a
    combination no single real fixture happens to exercise; this is a
    deliberate, labeled synthetic combination, never claimed as a capture.
    Mocks `_launch_agy` (patched by its own module's imported name, per
    AGENTS.md's Method section) so no subprocess or fake agy binary is
    needed."""

    _RESPONSE = json.dumps({
        "findings": [], "overall_correctness": "patch is correct",
        "overall_explanation": "ok", "overall_confidence_score": 0.9,
    })
    _DENIED = [{"action": "write_file", "display_name": "WriteToFile"}]
    _STREAM = (
        json.dumps({
            "event": "init", "conversation_id": "x",
            "init": {"agent": "agy-review"},
        }) + "\n"
        + json.dumps({
            "event": "result",
            "result": {
                "conversation_id": "x", "status": "SUCCESS", "response": _RESPONSE,
                "denied_actions": [{"action": "write_file", "display_name": "WriteToFile"}],
            },
        }) + "\n"
    )

    def _mock_launch(self, *args, **kwargs):
        return "bound", "Created conversation x", 0, self._STREAM.encode("utf-8"), b""

    def test_json_payload_includes_the_denied_actions_key(self):
        with mock.patch("companion.review._launch_agy", side_effect=self._mock_launch), \
                redirect_stdout(io.StringIO()) as out:
            code = review._run_live_review("/tmp/repo", "prompt", True)

        self.assertEqual(0, code)
        payload = json.loads(out.getvalue())
        self.assertEqual(self._DENIED, payload["denied_actions"])
        self.assertEqual("patch is correct", payload["overall_correctness"])

    def test_human_output_shows_the_degraded_notice(self):
        with mock.patch("companion.review._launch_agy", side_effect=self._mock_launch), \
                redirect_stdout(io.StringIO()) as out:
            code = review._run_live_review("/tmp/repo", "prompt", False)

        self.assertEqual(0, code)
        rendered = out.getvalue()
        self.assertIn("DEGRADED", rendered)
        self.assertIn("WriteToFile", rendered)
        self.assertIn("patch is correct", rendered)

    def test_no_denied_actions_key_is_still_present_but_empty(self):
        stream_no_denials = (
            json.dumps({"event": "init", "conversation_id": "x", "init": {"agent": "agy-review"}})
            + "\n"
            + json.dumps({
                "event": "result",
                "result": {"conversation_id": "x", "status": "SUCCESS", "response": self._RESPONSE},
            })
            + "\n"
        )

        def mock_launch(*args, **kwargs):
            return "bound", "Created conversation x", 0, stream_no_denials.encode("utf-8"), b""

        with mock.patch("companion.review._launch_agy", side_effect=mock_launch), \
                redirect_stdout(io.StringIO()) as out:
            code = review._run_live_review("/tmp/repo", "prompt", True)

        self.assertEqual(0, code)
        payload = json.loads(out.getvalue())
        self.assertEqual([], payload["denied_actions"])


class MidStreamCrashReviewTest(unittest.TestCase):
    """Headless runs that stream partial output and crash exit with code 3
    and emit AGY_ERROR on stderr (agy 1.2.10+). review._run_live_review
    must fail closed (exit code 1) and format the AGY_ERROR, rather than
    passing partial output to tolerant_parse and exiting 0."""

    def test_mid_stream_crash_with_exit_code_3_fails_closed(self):
        def mock_crash(*args, **kwargs):
            stderr = b'AGY_ERROR: {"code": 500, "status": "INTERNAL", "message": "model stream terminated unexpectedly"}\n'
            partial_stdout = b'{"event": "init", "conversation_id": "x"}\n'
            return "bound", "Created conversation x", 3, partial_stdout, stderr

        with mock.patch("companion.review._launch_agy", side_effect=mock_crash), \
                redirect_stderr(io.StringIO()) as err:
            code = review._run_live_review("/tmp/repo", "prompt", False)

        self.assertEqual(1, code)
        err_val = err.getvalue()
        self.assertIn("exited 3", err_val)
        self.assertIn("agy error [500]: model stream terminated unexpectedly", err_val)
        self.assertNotIn("with no output", err_val)


class UntrackedFileOnlyTest(unittest.TestCase):
    """The first TDD slice: a throwaway repo with exactly one untracked
    file resolves a working-tree target with a non-zero file count, even
    though `git diff --shortstat` would be empty for it."""

    def test_untracked_only_resolves_working_tree_with_nonzero_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(tmp)
            (repo / "new_file.txt").write_text("hello\n", encoding="utf-8")

            result = _run_review(repo, ["--json"])

        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["target"]["mode"], "working-tree")
        self.assertFalse(payload["nothing_to_review"])
        self.assertEqual(payload["size"]["files"], 1)


class UntrackedContentTest(unittest.TestCase):
    """`git diff` never shows an untracked file, so its content has to be
    added: otherwise agy approves a change it was never shown."""

    def _dry_run(self, repo, cwd=None, command="review", extra=()):
        result = subprocess.run(
            [sys.executable, str(COMPANION), command, "--dry-run", "--json", *extra],
            cwd=str(cwd or repo), env=_repo_env(), capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout), result.stderr

    def test_both_review_commands_send_untracked_content(self):
        for command in ("review", "adversarial-review"):
            with self.subTest(command=command), tempfile.TemporaryDirectory() as tmp:
                repo = _init_repo(tmp)
                (repo / "new ñ.py").write_text("print('new-content')\n", encoding="utf-8")
                payload, err = self._dry_run(repo, command=command)
                self.assertIn("+++ b/new ñ.py", payload["prompt"])
                self.assertIn("+print('new-content')", payload["prompt"])
                self.assertEqual(err, "")

    def test_from_a_subdirectory_the_whole_repo_is_covered(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(tmp)
            (repo / "sub").mkdir()
            (repo / "new.py").write_text("root-content\n", encoding="utf-8")
            payload, _ = self._dry_run(repo, cwd=repo / "sub")
        self.assertEqual(payload["size"]["files"], 1)
        self.assertIn("+root-content", payload["prompt"])

    def test_staged_scope_leaves_untracked_content_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(tmp)
            (repo / "new.py").write_text("new-content\n", encoding="utf-8")
            payload, _ = self._dry_run(repo, extra=("--scope", "staged"))
        self.assertNotIn("new-content", payload["prompt"])

    def test_withheld_files_are_named_to_agy_and_to_the_user(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(tmp)
            (repo / ".env").write_text("secret-content\n", encoding="utf-8")
            (repo / "blob.bin").write_bytes(b"\0binary-content")
            payload, err = self._dry_run(repo)
        self.assertNotIn("secret-content", payload["prompt"])
        self.assertNotIn("binary-content", payload["prompt"])
        for name in (".env", "blob.bin"):
            self.assertIn(name, payload["prompt"])
            self.assertIn(name, err)

    def test_oversized_untracked_content_is_cut_and_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(tmp)
            (repo / "a_big.txt").write_text("x\n" * 200000, encoding="utf-8")
            (repo / "b_small.txt").write_text("small-content\n", encoding="utf-8")
            payload, err = self._dry_run(repo)
        self.assertLess(len(payload["prompt"]), review._MAX_UNTRACKED_BYTES + 5000)
        self.assertIn("size limit", payload["prompt"])
        self.assertIn("a_big.txt", err)
        self.assertIn("b_small.txt", err)

    def test_oversized_crlf_file_is_never_cut_silently(self):
        # Splitting on CRLF would shrink the text back under the limit.
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(tmp)
            line = b"x" * 9 + b"\r\n"  # 11 bytes; the read cap falls on a line end
            cap = review._MAX_UNTRACKED_BYTES + 1
            first = b"x" * (cap % 11 + 9) + b"\r\n"
            (repo / "crlf.txt").write_bytes(first + line * (cap // 11 + 5))
            payload, err = self._dry_run(repo)
        self.assertIn("size limit", payload["prompt"])
        self.assertIn("crlf.txt", err)

    def test_non_utf8_change_does_not_crash_the_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(tmp)
            (repo / "latin.txt").write_bytes(b"caf\xe9\n")
            _git(repo, "add", ".")
            payload, _ = self._dry_run(repo)
        self.assertIn("+caf", payload["prompt"])


class StagedOnlyTest(unittest.TestCase):
    def test_scope_staged_sizes_only_the_index(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(tmp)
            (repo / "tracked.txt").write_text("one\n", encoding="utf-8")
            _git(repo, "add", "tracked.txt")
            _commit(repo, "seed")

            (repo / "staged.txt").write_text("two\n", encoding="utf-8")
            _git(repo, "add", "staged.txt")
            (repo / "unstaged.txt").write_text("three\n", encoding="utf-8")  # untracked, ignored

            result = _run_review(repo, ["--scope", "staged", "--json"])

        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["target"]["mode"], "staged")
        self.assertTrue(payload["target"]["explicit"])
        self.assertEqual(payload["size"]["files"], 1)
        self.assertEqual(payload["size"]["insertions"], 1)
        self.assertFalse(payload["nothing_to_review"])

    def test_scope_staged_with_empty_index_reports_nothing_to_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(tmp)
            (repo / "tracked.txt").write_text("one\n", encoding="utf-8")
            _git(repo, "add", "tracked.txt")
            _commit(repo, "seed")
            (repo / "unstaged.txt").write_text("edit\n", encoding="utf-8")  # untracked only

            result = _run_review(repo, ["--scope", "staged", "--json"])

        payload = json.loads(result.stdout)
        self.assertEqual(payload["target"]["mode"], "staged")
        self.assertTrue(payload["nothing_to_review"])
        self.assertEqual(payload["size"]["files"], 0)


class MixedWorkingTreeTest(unittest.TestCase):
    def test_mixed_staged_unstaged_and_untracked_counts_unique_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(tmp)
            (repo / "a.txt").write_text("a1\n", encoding="utf-8")
            (repo / "b.txt").write_text("b1\n", encoding="utf-8")
            _git(repo, "add", "a.txt", "b.txt")
            _commit(repo, "seed")

            # staged change
            (repo / "a.txt").write_text("a1\na2\n", encoding="utf-8")
            _git(repo, "add", "a.txt")
            # unstaged change on a different tracked file
            (repo / "b.txt").write_text("b1\nb2\n", encoding="utf-8")
            # untracked new file
            (repo / "c.txt").write_text("c1\n", encoding="utf-8")

            result = _run_review(repo, ["--json"])

        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["target"]["mode"], "working-tree")
        self.assertFalse(payload["target"]["explicit"])  # auto-selected because dirty
        self.assertEqual(payload["size"]["files"], 3)
        self.assertEqual(payload["size"]["insertions"], 2)


class BranchVsBaseTest(unittest.TestCase):
    def test_base_flag_diffs_against_explicit_ref(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(tmp)
            (repo / "file.txt").write_text("v1\n", encoding="utf-8")
            _git(repo, "add", "file.txt")
            _commit(repo, "seed")

            _git(repo, "checkout", "--quiet", "-b", "feature")
            (repo / "file.txt").write_text("v1\nv2\n", encoding="utf-8")
            _git(repo, "add", "file.txt")
            _commit(repo, "feature work")

            result = _run_review(repo, ["--base", "main", "--json"])

        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["target"]["mode"], "branch")
        self.assertEqual(payload["target"]["base_ref"], "main")
        self.assertTrue(payload["target"]["explicit"])
        self.assertEqual(payload["size"]["files"], 1)
        self.assertFalse(payload["nothing_to_review"])

    def test_scope_branch_detects_default_branch_without_base(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(tmp)
            (repo / "file.txt").write_text("v1\n", encoding="utf-8")
            _git(repo, "add", "file.txt")
            _commit(repo, "seed")

            _git(repo, "checkout", "--quiet", "-b", "feature")
            (repo / "file.txt").write_text("v1\nv2\n", encoding="utf-8")
            _git(repo, "add", "file.txt")
            _commit(repo, "feature work")

            result = _run_review(repo, ["--scope", "branch", "--json"])

        payload = json.loads(result.stdout)
        self.assertEqual(payload["target"]["mode"], "branch")
        self.assertEqual(payload["target"]["base_ref"], "main")
        self.assertEqual(payload["size"]["files"], 1)


class CleanNothingToReviewTest(unittest.TestCase):
    def test_clean_tree_with_no_commits_ahead_of_base_reports_nothing_to_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(tmp)
            (repo / "file.txt").write_text("v1\n", encoding="utf-8")
            _git(repo, "add", "file.txt")
            _commit(repo, "seed")

            result = _run_review(repo, ["--json"])

        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["target"]["mode"], "branch")
        self.assertTrue(payload["nothing_to_review"])
        self.assertEqual(payload["size"]["files"], 0)

    def test_human_output_distinguishes_nothing_to_review_from_resolved_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(tmp)
            (repo / "file.txt").write_text("v1\n", encoding="utf-8")
            _git(repo, "add", "file.txt")
            _commit(repo, "seed")

            nothing_result = _run_review(repo)

            (repo / "dirty.txt").write_text("new\n", encoding="utf-8")
            resolved_result = _run_review(repo)

        self.assertIn("Nothing to review", nothing_result.stdout)
        self.assertNotIn("Nothing to review", resolved_result.stdout)
        self.assertIn("Review target:", resolved_result.stdout)


class NotAGitRepositoryTest(unittest.TestCase):
    def test_outside_a_git_repo_is_a_clean_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = _run_review(Path(tmp), ["--json"])

        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("Traceback", result.stderr)
        self.assertIn("git repository", result.stderr)


class UnsupportedScopeTest(unittest.TestCase):
    def test_unsupported_scope_value_is_a_clean_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(tmp)
            result = _run_review(repo, ["--scope", "bogus"])

        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("Traceback", result.stderr)


class MissingDryRunTest(unittest.TestCase):
    """Without --dry-run, `review` now runs the M4 foreground live path
    (launches agy via subprocess) rather than the old "only supports
    --dry-run" stub error. This test must never be able to reach a REAL agy
    binary — it scopes PATH down to git plus an empty directory, so the live
    launch deterministically hits the clean "agy not found" error, proving
    the live path really did try to launch agy (not some other failure)
    without ever risking a real invocation."""

    def test_review_without_dry_run_is_a_clean_error_not_a_stub(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(tmp)
            (repo / "file.txt").write_text("v1\n", encoding="utf-8")
            _git(repo, "add", "file.txt")
            _commit(repo, "seed")
            (repo / "dirty.txt").write_text("new\n", encoding="utf-8")

            empty_bin = Path(tmp) / "empty"
            empty_bin.mkdir()
            git_dir = str(Path(shutil.which("git")).resolve().parent)
            env = _repo_env()
            env["PATH"] = os.pathsep.join([str(empty_bin), git_dir])

            result = subprocess.run(
                [sys.executable, str(COMPANION), "review"],
                cwd=str(repo),
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )

        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("Traceback", result.stderr)
        self.assertIn("agy", result.stderr.lower())


class AgyCommandVectorRequestsEventStreamTest(unittest.TestCase):
    """`_agy_command` is the one place both the foreground and background
    launch paths build their command vector — both must inherit
    `--output-format stream-json` from this single change. `--json-schema`
    is never added anywhere in this mission's diff, per the epic's settled
    verdict (docs/json-schema-verdict.md)."""

    def test_command_vector_requests_stream_json_output_format(self):
        cmd = review._agy_command("prompt text", "/tmp/agy.log")

        self.assertIn("--output-format", cmd)
        self.assertEqual(cmd[cmd.index("--output-format") + 1], "stream-json")
        self.assertNotIn("--json-schema", cmd)

    def test_command_vector_always_disables_slash_command_expansion(self):
        """`prompt` is verbatim user text (originating from `/agy:review`'s
        target selection and, via adversarial_review.py's free-text focus,
        `/agy:adversarial-review`), so a leading `/` must never be resolved
        as a **slash-command expansion**, which agy resolves in print mode
        from 1.1.9 on. Unconditional — no version check, since every
        supported binary is above that."""
        cmd = review._agy_command("prompt text", "/tmp/agy.log")
        self.assertIn("--disable-slash-commands", cmd)

    def test_command_vector_omits_new_project(self):
        cmd = review._agy_command("prompt text", "/tmp/agy.log")
        self.assertNotIn("--new-project", cmd)


class PromptTextTest(unittest.TestCase):
    def test_prompt_no_longer_carries_the_m2_placeholder(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(tmp)
            (repo / "new_file.txt").write_text("hello\n", encoding="utf-8")

            result = _run_review(repo, ["--json"])
            # The human report presents the same prompt text.
            human_result = _run_review(repo)

        payload = json.loads(result.stdout)
        self.assertNotIn("PLACEHOLDER", payload["prompt"])
        self.assertIn("Output only the JSON", payload["prompt"])
        self.assertIn("Prompt that would be sent to agy", human_result.stdout)


class ReviewModelAndEffortPassthroughTest(unittest.TestCase):
    def test_command_vector_appends_model_and_effort_when_supplied(self):
        cmd = review._agy_command(
            "prompt text", "/tmp/agy.log", model="gemini-3.8-flash-high", effort="max"
        )
        self.assertIn("--model", cmd)
        self.assertEqual(cmd[cmd.index("--model") + 1], "gemini-3.8-flash-high")
        self.assertIn("--effort", cmd)
        self.assertEqual(cmd[cmd.index("--effort") + 1], "max")

    def test_command_vector_omits_model_and_effort_when_none(self):
        cmd = review._agy_command("prompt text", "/tmp/agy.log")
        self.assertNotIn("--model", cmd)
        self.assertNotIn("--effort", cmd)

    def test_foreground_review_forwards_model_and_effort(self):
        with mock.patch("companion.review._launch_agy") as mock_launch, \
                mock.patch("companion.review.ensure_git_repository", return_value="/tmp/fake"), \
                mock.patch("companion.review.resolve_target", return_value={"label": "working tree", "mode": "working-tree"}), \
                mock.patch("companion.review.target_size", return_value={"files": 1, "insertions": 1, "deletions": 0}), \
                mock.patch("companion.review._diff_text", return_value="diff"), \
                mock.patch("companion.review._tracked_files", return_value=["file.py"]):
            mock_launch.return_value = (
                "bound", "Created conversation abc", 0,
                b'{"event":"result","result":{"status":"SUCCESS","response":"{}"}}\n', b""
            )
            args = SimpleNamespace(
                repo=None, dry_run=False, scope="auto", base=None, json=False,
                background=False, timeout=None, model="gemini-3.8-flash-high", effort="high",
            )
            exit_code = review.run(args)
            self.assertEqual(exit_code, 0)

        mock_launch.assert_called_once()
        _, kwargs = mock_launch.call_args
        self.assertEqual(kwargs.get("model"), "gemini-3.8-flash-high")
        self.assertEqual(kwargs.get("effort"), "high")

    def test_background_review_forwards_model_and_effort(self):
        calls = []
        def stub_spawn(cmd, cwd, stdout_path):
            calls.append(cmd)
            return mock.Mock(pid=12345)

        with tempfile.TemporaryDirectory() as repo:
            repo_root = Path(repo) / "my-repo"
            repo_root.mkdir()
            exit_code = review._run_background_review(
                str(repo_root), "review this diff", spawn=stub_spawn,
                model="custom-model", effort="low",
            )

        self.assertEqual(exit_code, 0)
        self.assertEqual(len(calls), 1)
        cmd = calls[0]
        self.assertIn("--model", cmd)
        self.assertEqual(cmd[cmd.index("--model") + 1], "custom-model")
        self.assertIn("--effort", cmd)
        self.assertEqual(cmd[cmd.index("--effort") + 1], "low")


if __name__ == "__main__":
    unittest.main()
