"""Unit tests for Claude Code lifecycle hooks (session_start, hooks.json)."""
import json
import os
import pathlib
import shlex
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
HOOKS_DIR = REPO_ROOT / "plugins" / "agy" / "scripts" / "hooks"
HOOKS_JSON = REPO_ROOT / "plugins" / "agy" / "hooks" / "hooks.json"
SESSION_HOOK_FIXTURES = REPO_ROOT / "tests" / "fixtures" / "session_hook"
sys.path.insert(0, str(HOOKS_DIR))

import session_start  # noqa: E402


class SessionStartHookTest(unittest.TestCase):
    def test_session_start_appends_env_var_to_claude_env_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = pathlib.Path(tmp) / "claude.env"
            orig_env = os.environ.get("CLAUDE_ENV_FILE")
            try:
                os.environ["CLAUDE_ENV_FILE"] = str(env_file)
                # Simulate stdin json
                import io
                old_stdin = sys.stdin
                sys.stdin = io.StringIO(json.dumps({"session_id": "test-session-1234"}))
                try:
                    ret = session_start.main()
                finally:
                    sys.stdin = old_stdin

                self.assertEqual(ret, 0)
                content = env_file.read_text(encoding="utf-8")
                self.assertIn("export AGY_COMPANION_SESSION_ID=test-session-1234", content)
            finally:
                if orig_env is None:
                    os.environ.pop("CLAUDE_ENV_FILE", None)
                else:
                    os.environ["CLAUDE_ENV_FILE"] = orig_env

    def test_session_id_with_shell_metacharacters_is_safely_quoted(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = pathlib.Path(tmp) / "claude.env"
            weird_id = 'sess $(echo pwned) "quoted"'
            subprocess.run(
                [sys.executable, str(HOOKS_DIR / "session_start.py")],
                input=json.dumps({"session_id": weird_id}),
                env=dict(os.environ, CLAUDE_ENV_FILE=str(env_file)),
                text=True,
                check=True,
            )
            out = subprocess.run(
                ["/bin/sh", "-c", '. "$1"; printf %s "$AGY_COMPANION_SESSION_ID"', "sh", str(env_file)],
                capture_output=True, text=True, check=True,
            ).stdout
            self.assertEqual(out, weird_id)


class SharedStateDirTest(unittest.TestCase):
    """Claude Code exports $CLAUDE_PLUGIN_DATA to hook processes and NOT to
    the Bash commands that run the companion. Each test keeps that split:
    the variable is present for a hook, absent for a companion call."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name).resolve()
        # A space and a quote-sensitive character: the path is sourced by a shell.
        self.plugin_data = self.root / "plugin $data dir"
        self.env_file = self.root / "claude.env"
        self.repo = self.root / "repo"
        self.bin = self.root / "bin"
        for directory in (self.plugin_data, self.repo, self.bin, self.root / "tmp"):
            directory.mkdir()
        self.base_env = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(self.root),
            "TMPDIR": str(self.root / "tmp"),
        }
        subprocess.run(["git", "init", "-q", str(self.repo)], env=self.base_env, check=True)

    def _hook(self, script, payload, **env):
        return subprocess.run(
            [sys.executable, str(HOOKS_DIR / script)],
            input=json.dumps(payload), env=dict(self.base_env, **env),
            capture_output=True, text=True, check=True,
        ).stdout

    def _start_session(self, **env):
        env.setdefault("CLAUDE_PLUGIN_DATA", str(self.plugin_data))
        self._hook("session_start.py", {"session_id": "s1"},
                   CLAUDE_ENV_FILE=str(self.env_file), **env)

    def _bash(self, command, **env):
        """Run `command` as the Bash tool does: env file sourced first."""
        return subprocess.run(
            ["/bin/sh", "-c", '. "$1"; ' + command, "sh", str(self.env_file)],
            cwd=str(self.repo), env=dict(self.base_env, **env),
            stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True,
        ).stdout

    def test_exported_data_dir_survives_shell_sourcing(self):
        self._start_session()
        self.assertEqual(
            self._bash('printf %s "$AGY_COMPANION_DATA"'), str(self.plugin_data)
        )

    def test_already_set_data_dir_is_not_overridden(self):
        self._start_session(AGY_COMPANION_DATA="/pinned")
        self.assertEqual(
            self._bash('printf %s "$AGY_COMPANION_DATA"', AGY_COMPANION_DATA="/pinned"),
            "/pinned",
        )

    def test_gate_enabled_by_setup_is_seen_by_the_stop_hook(self):
        self._start_session()
        companion = HOOKS_DIR.parent / "agy_companion.py"
        self._bash("{} {} setup --enable-review-gate --json".format(
            shlex.quote(sys.executable), shlex.quote(str(companion))))

        (self.repo / "a.txt").write_text("x", encoding="utf-8")
        fake_agy = self.bin / "agy"
        fake_agy.write_text("#!/bin/sh\necho 'BLOCK: reached agy'\n", encoding="utf-8")
        fake_agy.chmod(0o755)
        out = self._hook(
            "stop_review_gate.py", {"session_id": "s1", "cwd": str(self.repo)},
            CLAUDE_PLUGIN_DATA=str(self.plugin_data),
            PATH="{}:{}".format(self.bin, self.base_env["PATH"]),
        )
        self.assertEqual(json.loads(out)["decision"], "block")


class HooksRegistrationTest(unittest.TestCase):
    def test_hooks_json_does_not_register_session_end(self):
        data = json.loads(HOOKS_JSON.read_text(encoding="utf-8"))
        hooks = data.get("hooks", {})
        self.assertNotIn("SessionEnd", hooks)
        self.assertIn("SessionStart", hooks)
        self.assertIn("Stop", hooks)
        self.assertFalse((HOOKS_DIR / "session_end.py").exists())


def _load_events(name):
    """Every parsed NDJSON event of one committed `session_hook` capture.
    Duplicated per test module on purpose — see AGENTS.md's "Duplicate small
    test helpers per file; never import across `tests.*`"."""
    path = SESSION_HOOK_FIXTURES / name
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _system_event(events, subtype):
    for event in events:
        if event.get("type") == "system" and event.get("subtype") == subtype:
            return event
    return None


def _bash_commands_and_results(events):
    commands, results = [], []
    for event in events:
        for block in (event.get("message") or {}).get("content") or []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                commands.append((block.get("input") or {}).get("command") or "")
            elif block.get("type") == "tool_result":
                content = block.get("content")
                if isinstance(content, list):
                    content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
                results.append(content or "")
    return commands, results


class SessionHookLiveCaptureFixtureTest(unittest.TestCase):
    """Holds the committed `tests/fixtures/session_hook/` bytes — real
    `claude -p --output-format stream-json` output captured by
    `tools/live_session_hook_capture.py` — against the two hypotheses the
    `modernize-127` epic named. See that directory's PROVENANCE.md.

    These never run `claude` or `agy`; they parse committed bytes, the same
    way `tests/test_log_fidelity.py` holds regexes against real agy logs.
    """

    PROBE1 = "2026-09-19-probe1-agy-status.stream.ndjson"
    PROBE2 = "2026-09-19-probe2-env-value.stream.ndjson"

    def test_provenance_records_which_plugin_directory_the_capture_loaded(self):
        self.assertTrue((SESSION_HOOK_FIXTURES / "PROVENANCE.md").is_file())

    def test_session_start_hook_actually_ran_and_exited_zero(self):
        """Refutes hypothesis (a) — "the hooks never ran, because Claude Code
        loaded the plugin's hook configuration from the stale 0.2.0
        marketplace cache, which has no hooks/ directory at all"."""
        for name in (self.PROBE1, self.PROBE2):
            events = _load_events(name)
            response = _system_event(events, "hook_response")
            self.assertIsNotNone(response, "{}: no hook_response event at all".format(name))
            self.assertEqual(response["hook_event"], "SessionStart")
            self.assertEqual(response["exit_code"], 0)
            self.assertEqual(response["outcome"], "success")
            self.assertEqual(response["stderr"], "")
            # Exactly one SessionStart hook ran, which is what lets the
            # PROVENANCE attribute it to this plugin.
            started = [
                e for e in events
                if e.get("type") == "system" and e.get("subtype") == "hook_started"
            ]
            self.assertEqual(len(started), 1, "{}: expected one hook_started".format(name))

    def test_capture_loaded_the_agy_plugin_from_the_directory_marketplace_source(self):
        """The loaded directory is read off the `init` event, never assumed —
        and it is the live 0.3.0 source, not the stale 0.2.0 install cache."""
        for name in (self.PROBE1, self.PROBE2):
            init = _system_event(_load_events(name), "init")
            self.assertIsNotNone(init, "{}: no init event".format(name))
            agy = [p for p in init.get("plugins") or [] if p.get("name") == "agy"]
            self.assertEqual(len(agy), 1, "{}: expected exactly one agy plugin".format(name))
            self.assertEqual(
                agy[0]["path"],
                "/Users/REDACTED/workspace/code/japan4/work/lab/agy-plugin-cc/plugins/agy",
            )
            self.assertEqual(agy[0]["version"], "0.3.0")
            self.assertNotIn("plugins/cache/agy", agy[0]["path"])

    def test_env_var_reaches_a_subprocess_with_the_exact_pinned_session_id(self):
        """Refutes hypothesis (b) — "the hooks ran ... but the exported
        variable does not reach a companion subprocess". Asserts the exact
        value, not merely that something was set."""
        events = _load_events(self.PROBE2)
        session_id = _system_event(events, "init")["session_id"]
        _, results = _bash_commands_and_results(events)
        self.assertIn(
            "MEASURED_ENV AGY_COMPANION_SESSION_ID='{}'".format(session_id),
            "\n".join(results),
        )

    def test_agy_status_companion_saw_the_session_and_scoped_to_it(self):
        """The production invocation (`/agy:status`) against a **state dir**
        seeded with one matching and one sentinel **job**. Asserts what must
        be ABSENT as well as present — per AGENTS.md, a row-presence-only
        assertion would pass just as happily against an unscoped table."""
        events = _load_events(self.PROBE1)
        commands, results = _bash_commands_and_results(events)
        table = "\n".join(results)
        self.assertEqual(
            commands,
            [
                'python3 "/Users/REDACTED/workspace/code/japan4/work/lab/agy-plugin-cc'
                '/plugins/agy/scripts/agy_companion.py" status'
            ],
        )
        self.assertIn("seeded-match-job", table)
        self.assertNotIn("seeded-other-job", table)
        self.assertNotIn("No agy jobs", table)
        # The sentinel job really was seeded — otherwise its absence above
        # would prove nothing.
        seeded = json.loads(
            (SESSION_HOOK_FIXTURES / "2026-09-19-probe1-seeded-state.json").read_text(
                encoding="utf-8"
            )
        )
        by_id = {job["id"]: job for job in seeded["jobs"]}
        self.assertEqual(by_id["seeded-match-job"]["session_id"], events[0]["session_id"])
        self.assertEqual(
            by_id["seeded-other-job"]["session_id"], "SENTINEL-NOT-THE-CAPTURED-SESSION"
        )

    def test_no_captured_session_ever_invoked_agy(self):
        """The `tool_use` blocks are the complete list of commands the
        captured sessions ran; this mission spends no agy quota."""
        for name in (self.PROBE1, self.PROBE2):
            commands, _ = _bash_commands_and_results(_load_events(name))
            self.assertTrue(commands, "{}: no commands captured at all".format(name))
            for command in commands:
                self.assertTrue(
                    command.startswith("python3 "),
                    "{}: captured a non-python3 command: {!r}".format(name, command),
                )
                self.assertNotIn("agy -p", command)


if __name__ == "__main__":
    unittest.main()
