import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "plugins" / "agy" / "scripts"))

from companion import state  # noqa: E402
from companion import setup as setup_module  # noqa: E402
from hooks import stop_review_gate  # noqa: E402


class StopReviewGateSetupToggleTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old_plugin_data = os.environ.get(state.PLUGIN_DATA_ENV)
        os.environ[state.PLUGIN_DATA_ENV] = self._tmp.name
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        if self._old_plugin_data is not None:
            os.environ[state.PLUGIN_DATA_ENV] = self._old_plugin_data
        else:
            os.environ.pop(state.PLUGIN_DATA_ENV, None)

    def test_enable_and_disable_review_gate_in_setup(self):
        with tempfile.TemporaryDirectory() as repo:
            repo_path = Path(repo)
            # Initialize a git repo
            subprocess.run(["git", "init"], cwd=str(repo_path), check=True, stdout=subprocess.DEVNULL)

            # Initially disabled by default
            config = state.get_config(str(repo_path))
            self.assertFalse(config.get("stop_review_gate"))

            # Enable review gate
            args = mock.Mock(
                repo=str(repo_path),
                enable_review_gate=True,
                disable_review_gate=False,
                json=True,
            )
            with mock.patch("shutil.which", return_value=None):
                setup_module.run(args)

            config = state.get_config(str(repo_path))
            self.assertTrue(config.get("stop_review_gate"))

            # Disable review gate
            args = mock.Mock(
                repo=str(repo_path),
                enable_review_gate=False,
                disable_review_gate=True,
                json=True,
            )
            with mock.patch("shutil.which", return_value=None):
                setup_module.run(args)

            config = state.get_config(str(repo_path))
            self.assertFalse(config.get("stop_review_gate"))


class StopReviewGateHookLogicTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old_plugin_data = os.environ.get(state.PLUGIN_DATA_ENV)
        os.environ[state.PLUGIN_DATA_ENV] = self._tmp.name
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        if self._old_plugin_data is not None:
            os.environ[state.PLUGIN_DATA_ENV] = self._old_plugin_data
        else:
            os.environ.pop(state.PLUGIN_DATA_ENV, None)

    def _init_repo(self):
        repo_dir = tempfile.mkdtemp(dir=self._tmp.name)
        subprocess.run(["git", "init"], cwd=repo_dir, check=True, stdout=subprocess.DEVNULL)
        subprocess.run(
            ["git", "config", "user.email", "test@example.com"],
            cwd=repo_dir, check=True, stdout=subprocess.DEVNULL
        )
        subprocess.run(
            ["git", "config", "user.name", "Test"],
            cwd=repo_dir, check=True, stdout=subprocess.DEVNULL
        )
        return repo_dir

    def test_gate_disabled_allows_immediately_without_subprocess(self):
        repo_dir = self._init_repo()
        # Create uncommitted file
        (Path(repo_dir) / "foo.txt").write_text("hello", encoding="utf-8")

        payload = {"cwd": repo_dir, "session_id": "sess-123"}
        with mock.patch("sys.stdin", io.StringIO(json.dumps(payload))):
            with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                with mock.patch("subprocess.run") as mock_subproc:
                    with mock.patch.object(stop_review_gate, "run_stop_review") as mock_rev:
                        with mock.patch.object(stop_review_gate, "_is_git_dirty") as mock_dirty:
                            stop_review_gate.main()
                            self.assertEqual(mock_subproc.call_count, 0)
                            self.assertEqual(mock_rev.call_count, 0)
                            self.assertEqual(mock_dirty.call_count, 0)
        res = json.loads(out.getvalue())
        self.assertEqual(res["decision"], "approve")

    def test_find_git_root_walks_parents_and_supports_git_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Non-git directory returns None without subprocess
            non_git = root / "plain"
            non_git.mkdir()
            with mock.patch("subprocess.run") as mock_subproc:
                self.assertIsNone(stop_review_gate._find_git_root(str(non_git)))
                self.assertEqual(mock_subproc.call_count, 0)

            # Standard .git directory found from nested subdirectory
            repo = root / "repo"
            (repo / ".git").mkdir(parents=True)
            nested = repo / "a" / "b"
            nested.mkdir(parents=True)
            with mock.patch("subprocess.run") as mock_subproc:
                found = stop_review_gate._find_git_root(str(nested))
                self.assertEqual(found, str(repo.resolve()))
                self.assertEqual(mock_subproc.call_count, 0)

            # Worktree-style .git file also detected
            wt = root / "worktree"
            wt.mkdir()
            (wt / ".git").write_text("gitdir: /some/path\n", encoding="utf-8")
            wt_sub = wt / "sub"
            wt_sub.mkdir()
            with mock.patch("subprocess.run") as mock_subproc:
                found_wt = stop_review_gate._find_git_root(str(wt_sub))
                self.assertEqual(found_wt, str(wt.resolve()))
                self.assertEqual(mock_subproc.call_count, 0)

    def test_gate_enabled_but_git_clean_allows_without_review(self):
        repo_dir = self._init_repo()
        state.set_config(repo_dir, "stop_review_gate", True)

        payload = {"cwd": repo_dir, "session_id": "sess-123"}
        with mock.patch("sys.stdin", io.StringIO(json.dumps(payload))):
            with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                with mock.patch.object(stop_review_gate, "run_stop_review") as mock_rev:
                    stop_review_gate.main()
                    self.assertEqual(mock_rev.call_count, 0)
        res = json.loads(out.getvalue())
        self.assertEqual(res["decision"], "approve")

    def test_continuation_active_allows_immediately(self):
        repo_dir = self._init_repo()
        state.set_config(repo_dir, "stop_review_gate", True)
        (Path(repo_dir) / "dirty.txt").write_text("dirty", encoding="utf-8")

        payload = {"cwd": repo_dir, "session_id": "sess-123", "continuation_active": True}
        with mock.patch("sys.stdin", io.StringIO(json.dumps(payload))):
            with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                with mock.patch.object(stop_review_gate, "run_stop_review") as mock_rev:
                    stop_review_gate.main()
                    self.assertEqual(mock_rev.call_count, 0)
        res = json.loads(out.getvalue())
        self.assertEqual(res["decision"], "approve")

    def test_stop_hook_active_allows_immediately(self):
        repo_dir = self._init_repo()
        state.set_config(repo_dir, "stop_review_gate", True)
        (Path(repo_dir) / "dirty.txt").write_text("dirty", encoding="utf-8")

        payload = {"cwd": repo_dir, "session_id": "sess-123", "stop_hook_active": True}
        with mock.patch("sys.stdin", io.StringIO(json.dumps(payload))):
            with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                with mock.patch.object(stop_review_gate, "run_stop_review") as mock_rev:
                    stop_review_gate.main()
                    self.assertEqual(mock_rev.call_count, 0)
        res = json.loads(out.getvalue())
        self.assertEqual(res["decision"], "approve")

    def test_continuation_flags_short_circuit_before_git_or_disk_io(self):
        for flag in ("stop_hook_active", "continuation_active"):
            payload = {"cwd": "/nonexistent/path", "session_id": "sess-123", flag: True}
            with mock.patch("sys.stdin", io.StringIO(json.dumps(payload))):
                with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                    with mock.patch("subprocess.run") as mock_subproc:
                        with mock.patch.object(stop_review_gate, "_find_git_root") as mock_find:
                            with mock.patch.object(state, "get_config") as mock_cfg:
                                ret = stop_review_gate.main()
                                self.assertEqual(ret, 0)
                                self.assertEqual(mock_subproc.call_count, 0)
                                self.assertEqual(mock_find.call_count, 0)
                                self.assertEqual(mock_cfg.call_count, 0)
            res = json.loads(out.getvalue())
            self.assertEqual(res["decision"], "approve")

    def test_dirty_repo_blocks_when_agy_reports_block(self):
        repo_dir = self._init_repo()
        state.set_config(repo_dir, "stop_review_gate", True)
        (Path(repo_dir) / "dirty.txt").write_text("dirty", encoding="utf-8")

        payload = {"cwd": repo_dir, "session_id": "sess-456"}
        with mock.patch("sys.stdin", io.StringIO(json.dumps(payload))):
            with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                with mock.patch.object(
                    stop_review_gate, "run_stop_review", return_value=(False, "found syntax error")
                ):
                    stop_review_gate.main()
        res = json.loads(out.getvalue())
        self.assertEqual(res["decision"], "block")
        self.assertIn("found syntax error", res["reason"])

    def test_circuit_breaker_allows_on_second_attempt_in_same_turn(self):
        repo_dir = self._init_repo()
        state.set_config(repo_dir, "stop_review_gate", True)
        (Path(repo_dir) / "dirty.txt").write_text("dirty", encoding="utf-8")

        payload = {"cwd": repo_dir, "session_id": "sess-breaker"}

        # First run: blocked
        with mock.patch("sys.stdin", io.StringIO(json.dumps(payload))):
            with mock.patch("sys.stdout", new_callable=io.StringIO) as out1:
                with mock.patch.object(
                    stop_review_gate, "run_stop_review", return_value=(False, "issue")
                ):
                    stop_review_gate.main()
        res1 = json.loads(out1.getvalue())
        self.assertEqual(res1["decision"], "block")

        # Second run with same session_id: circuit breaker trips, allows stop without running review!
        with mock.patch("sys.stdin", io.StringIO(json.dumps(payload))):
            with mock.patch("sys.stdout", new_callable=io.StringIO) as out2:
                with mock.patch.object(stop_review_gate, "run_stop_review") as mock_rev:
                    stop_review_gate.main()
                    self.assertEqual(mock_rev.call_count, 0)
        res2 = json.loads(out2.getvalue())
        self.assertEqual(res2["decision"], "approve")

    def test_run_stop_review_parsing(self):
        repo_dir = self._init_repo()

        # ALLOW case
        mock_proc_allow = mock.Mock(returncode=0, stdout="ALLOW: clean changes\nExtra info", stderr="")
        with mock.patch("subprocess.run", return_value=mock_proc_allow):
            allow, reason = stop_review_gate.run_stop_review(repo_dir, {})
            self.assertTrue(allow)
            self.assertIsNone(reason)

        # BLOCK case
        mock_proc_block = mock.Mock(returncode=0, stdout="BLOCK: broken contract\nDetails here", stderr="")
        with mock.patch("subprocess.run", return_value=mock_proc_block):
            allow, reason = stop_review_gate.run_stop_review(repo_dir, {})
            self.assertFalse(allow)
            self.assertIn("broken contract", reason)

        # Fail open on error
        mock_proc_fail = mock.Mock(returncode=1, stdout="", stderr="crash")
        with mock.patch("subprocess.run", return_value=mock_proc_fail):
            allow, reason = stop_review_gate.run_stop_review(repo_dir, {})
            self.assertTrue(allow)

        # Fail open on timeout
        with mock.patch("subprocess.run", side_effect=subprocess.TimeoutExpired(cmd=["agy"], timeout=20)):
            allow, reason = stop_review_gate.run_stop_review(repo_dir, {})
            self.assertTrue(allow)

    def test_run_stop_review_command_flags_and_optional_model(self):
        repo_dir = self._init_repo()
        real_run = subprocess.run

        def _run_side_effect(cmd, *args, **kwargs):
            if cmd[0] == "agy":
                return mock.Mock(returncode=0, stdout="ALLOW: looks good\n", stderr="")
            return real_run(cmd, *args, **kwargs)

        # Default (config=None), empty config, and blank model: no --model
        for cfg in (None, {}, {"stop_review_gate_model": ""}, {"stop_review_gate_model": "   "}):
            with mock.patch("subprocess.run", side_effect=_run_side_effect) as mock_run:
                if cfg is None:
                    allow, _ = stop_review_gate.run_stop_review(repo_dir, {})
                else:
                    allow, _ = stop_review_gate.run_stop_review(repo_dir, {}, config=cfg)
                self.assertTrue(allow)

            agy_calls = [c[0][0] for c in mock_run.call_args_list if c[0][0][0] == "agy"]
            self.assertEqual(len(agy_calls), 1)
            cmd = agy_calls[0]
            # agy takes whatever follows -p as the prompt, a flag included.
            self.assertEqual(cmd[-2], "-p")
            self.assertIn("<task>", cmd[-1])
            self.assertEqual(cmd[cmd.index("--agent") + 1], "agy-stop-gate")
            self.assertNotIn("--dangerously-skip-permissions", cmd)
            self.assertNotIn("gemini-3.8-flash-high", cmd)
            self.assertNotIn("--model", cmd)
            self.assertIn("--sandbox", cmd)
            self.assertIn("--disable-slash-commands", cmd)
            self.assertEqual(cmd[cmd.index("--effort") + 1], "low")
            self.assertEqual(cmd[cmd.index("--print-timeout") + 1], "15s")

        # Configured model: --model <name> appended
        with mock.patch("subprocess.run", side_effect=_run_side_effect) as mock_run:
            allow, _ = stop_review_gate.run_stop_review(
                repo_dir, {}, config={"stop_review_gate_model": "gemini-2.5-flash"}
            )
            self.assertTrue(allow)
        agy_calls = [c[0][0] for c in mock_run.call_args_list if c[0][0][0] == "agy"]
        self.assertEqual(len(agy_calls), 1)
        cmd = agy_calls[0]
        self.assertIn("--model", cmd)
        self.assertEqual(cmd[cmd.index("--model") + 1], "gemini-2.5-flash")
        self.assertNotIn("--dangerously-skip-permissions", cmd)
        self.assertNotIn("gemini-3.8-flash-high", cmd)

    def test_run_stop_review_splices_git_diff_and_caps_at_32768_bytes(self):
        repo_dir = self._init_repo()
        real_run = subprocess.run
        target_file = Path(repo_dir) / "app.py"
        target_file.write_text("print('v1')\n", encoding="utf-8")

        def _capture_prompt_run(cmd, *args, **kwargs):
            if cmd[0] == "agy":
                return mock.Mock(returncode=0, stdout="ALLOW: ok\n", stderr="")
            return real_run(cmd, *args, **kwargs)

        # Unborn branch fallback (`git diff` when `HEAD` doesn't exist yet)
        subprocess.run(["git", "add", "app.py"], cwd=repo_dir, check=True, stdout=subprocess.DEVNULL)
        target_file.write_text("print('unborn-edit')\n", encoding="utf-8")
        with mock.patch("subprocess.run", side_effect=_capture_prompt_run) as mock_run:
            stop_review_gate.run_stop_review(repo_dir, {})
        agy_cmd = [c[0][0] for c in mock_run.call_args_list if c[0][0][0] == "agy"][0]
        prompt = agy_cmd[-1]
        self.assertNotIn("{{DIFF_BLOCK}}", prompt)
        self.assertIn("unborn-edit", prompt)

        # Committed baseline + normal tracked diff against HEAD
        subprocess.run(["git", "add", "app.py"], cwd=repo_dir, check=True, stdout=subprocess.DEVNULL)
        subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, stdout=subprocess.DEVNULL)
        target_file.write_text("print('v2-change')\n", encoding="utf-8")
        with mock.patch("subprocess.run", side_effect=_capture_prompt_run) as mock_run:
            stop_review_gate.run_stop_review(repo_dir, {})
        agy_cmd = [c[0][0] for c in mock_run.call_args_list if c[0][0][0] == "agy"][0]
        prompt = agy_cmd[-1]
        self.assertNotIn("{{DIFF_BLOCK}}", prompt)
        self.assertIn("v2-change", prompt)

        # Oversized diff (> 32768 bytes) is truncated with a clear marker
        large_content = ("x" * 100 + "\n") * 450  # ~45KB diff
        target_file.write_text(large_content, encoding="utf-8")
        with mock.patch("subprocess.run", side_effect=_capture_prompt_run) as mock_run:
            stop_review_gate.run_stop_review(repo_dir, {})
        agy_cmd = [c[0][0] for c in mock_run.call_args_list if c[0][0][0] == "agy"][0]
        prompt = agy_cmd[-1]
        self.assertIn("truncated", prompt.lower())
        self.assertLess(len(prompt.encode("utf-8")), 40000)

    def _review_prompt(self, repo_dir):
        real_run = subprocess.run

        def _run(cmd, *args, **kwargs):
            if cmd[0] == "agy":
                return mock.Mock(returncode=0, stdout="ALLOW: ok\n", stderr="")
            return real_run(cmd, *args, **kwargs)

        with mock.patch("subprocess.run", side_effect=_run) as mock_run:
            stop_review_gate.run_stop_review(repo_dir, {})
        return [c[0][0] for c in mock_run.call_args_list if c[0][0][0] == "agy"][0][-1]

    def test_untracked_files_are_part_of_the_reviewed_diff(self):
        repo_dir = self._init_repo()
        root = Path(repo_dir)
        (root / ".gitignore").write_text("ignored.py\n", encoding="utf-8")
        (root / "ignored.py").write_text("ignored-content\n", encoding="utf-8")
        (root / "brand new ñ.py").write_text("print('untracked-content')\n", encoding="utf-8")
        (root / "blob.bin").write_bytes(b"\x00binary-content")
        prompt = self._review_prompt(repo_dir)
        self.assertIn("+++ b/brand new ñ.py", prompt)
        self.assertIn("+print('untracked-content')", prompt)
        self.assertNotIn("ignored-content", prompt)
        self.assertIn("blob.bin", prompt)
        self.assertNotIn("binary-content", prompt)

    def test_untracked_secrets_and_symlinks_are_named_but_never_sent(self):
        repo_dir = self._init_repo()
        root = Path(repo_dir)
        outside = Path(self._tmp.name) / "outside.txt"
        outside.write_text("outside-content\n", encoding="utf-8")
        (root / "link.txt").symlink_to(outside)
        names = (
            ".env", ".env.local", ".envrc", "prod.env", "server.pem", "cert.PFX",
            "sub/id_rsa", "id_ecdsa", ".npmrc", ".netrc", ".pypirc", "prod.tfvars",
            "credentials.json", "app-secrets.yaml", ".aws/config", "secrets/db.txt",
        )
        for name in names:
            (root / name).parent.mkdir(exist_ok=True)
            (root / name).write_text("secret-content\n", encoding="utf-8")
        prompt = self._review_prompt(repo_dir)
        self.assertNotIn("secret-content", prompt)
        self.assertNotIn("outside-content", prompt)
        for name in names + ("link.txt",):
            self.assertIn(name, prompt)

    def _stop_with_background_command(self, command):
        repo_dir = self._init_repo()
        state.set_config(repo_dir, "stop_review_gate", True)
        (Path(repo_dir) / "dirty.txt").write_text("dirty", encoding="utf-8")
        payload = {"cwd": repo_dir, "session_id": "s", "background_tasks": [
            {"id": "b1", "type": "shell", "status": "running", "command": command},
        ]}
        with mock.patch("sys.stdin", io.StringIO(json.dumps(payload))), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out, \
                mock.patch.object(stop_review_gate, "run_stop_review", return_value=(False, "x")):
            stop_review_gate.main()
        return json.loads(out.getvalue())["decision"]

    def test_gate_waits_for_a_running_delegate(self):
        # agy is still editing the tree; the Stop after it finishes reviews it.
        command = "python3 \"/p/scripts/agy_companion.py\" delegate - <<'AGY_TASK'\nx\nAGY_TASK"
        self.assertEqual(self._stop_with_background_command(command), "approve")

    def test_other_background_tasks_do_not_skip_the_gate(self):
        self.assertEqual(self._stop_with_background_command("npm run dev"), "block")

    def test_failing_untracked_listing_keeps_the_tracked_diff(self):
        repo_dir = self._init_repo()
        tracked = Path(repo_dir) / "app.py"
        tracked.write_text("v1\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo_dir, check=True)
        tracked.write_text("tracked-edit\n", encoding="utf-8")
        real = stop_review_gate._run_git_diff

        def _slow_listing(root, args):
            if args[0] == "ls-files":
                raise subprocess.TimeoutExpired(cmd=["git"], timeout=5)
            return real(root, args)

        with mock.patch.object(stop_review_gate, "_run_git_diff", side_effect=_slow_listing):
            self.assertIn("tracked-edit", self._review_prompt(repo_dir))

    def test_large_untracked_file_is_capped(self):
        repo_dir = self._init_repo()
        (Path(repo_dir) / "big.txt").write_text("x\n" * 200000, encoding="utf-8")
        prompt = self._review_prompt(repo_dir)
        self.assertIn("diff truncated", prompt)
        self.assertLess(len(prompt.encode("utf-8")), 40000)

    def test_prompt_template_includes_diff_block_and_read_only_instruction(self):
        prompt_path = REPO_ROOT / "plugins" / "agy" / "prompts" / "stop-review-gate.md"
        text = prompt_path.read_text(encoding="utf-8")
        self.assertIn("{{DIFF_BLOCK}}", text)
        self.assertIn("{{CLAUDE_RESPONSE_BLOCK}}", text)
        self.assertIn("read-only", text.lower())
        self.assertIn("do not edit", text.lower())

    def test_stop_hook_active_clears_breaker_so_next_user_turn_is_reviewed(self):
        repo_dir = self._init_repo()
        state.set_config(repo_dir, "stop_review_gate", True)
        (Path(repo_dir) / "dirty.txt").write_text("dirty", encoding="utf-8")

        # Turn 1: gate blocks and trips the circuit breaker.
        payload1 = {"cwd": repo_dir, "session_id": "sess-turns"}
        with mock.patch("sys.stdin", io.StringIO(json.dumps(payload1))), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out1, \
                mock.patch.object(stop_review_gate, "run_stop_review", return_value=(False, "bug")):
            stop_review_gate.main()
        self.assertEqual(json.loads(out1.getvalue())["decision"], "block")

        # Turn 1 continuation: stop_hook_active=True allows AND clears the breaker.
        payload_cont = {"cwd": repo_dir, "session_id": "sess-turns", "stop_hook_active": True}
        with mock.patch("sys.stdin", io.StringIO(json.dumps(payload_cont))), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out_cont:
            stop_review_gate.main()
        self.assertEqual(json.loads(out_cont.getvalue())["decision"], "approve")

        # Turn 2 (brand new user turn): must NOT be skipped by the stale Turn 1 marker.
        payload2 = {"cwd": repo_dir, "session_id": "sess-turns"}
        with mock.patch("sys.stdin", io.StringIO(json.dumps(payload2))), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out2, \
                mock.patch.object(stop_review_gate, "run_stop_review", return_value=(False, "bug2")) as mock_rev:
            stop_review_gate.main()
            self.assertEqual(mock_rev.call_count, 1)
        self.assertEqual(json.loads(out2.getvalue())["decision"], "block")

    def test_unborn_branch_staged_only_changes_are_included_in_diff(self):
        repo_dir = self._init_repo()
        staged_file = Path(repo_dir) / "staged_only.py"
        staged_file.write_text("print('staged-on-unborn')\n", encoding="utf-8")
        subprocess.run(["git", "add", "staged_only.py"], cwd=repo_dir, check=True)
        prompt = self._review_prompt(repo_dir)
        self.assertIn("staged-on-unborn", prompt)
        self.assertNotIn("(no diff)", prompt)

    def test_run_stop_review_runs_in_staged_hermetic_agent_workspace(self):
        repo_dir = self._init_repo()
        observed = {}
        real_run = subprocess.run

        def _capture(cmd, *args, **kwargs):
            if cmd[0] == "agy":
                cwd = Path(kwargs["cwd"])
                observed["cwd"] = cwd
                observed["agent_exists"] = (cwd / ".agents" / "agents" / "agy-stop-gate" / "agent.md").is_file()
                return mock.Mock(returncode=0, stdout="ALLOW: ok\n", stderr="")
            return real_run(cmd, *args, **kwargs)

        with mock.patch("subprocess.run", side_effect=_capture):
            allow, _ = stop_review_gate.run_stop_review(repo_dir, {})
        self.assertTrue(allow)
        self.assertTrue(observed["agent_exists"])
        self.assertNotEqual(str(observed["cwd"]), str(Path(repo_dir).resolve()))

    def test_fake_agy_rejects_flag_immediately_after_p(self):
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "tests" / "fake_agy.py"), "-p", "--effort", "low", "prompt"],
            capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("-p", proc.stderr)


if __name__ == "__main__":
    unittest.main()
