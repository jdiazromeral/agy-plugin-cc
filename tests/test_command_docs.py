"""The command docs are the prompt Claude follows, so the parts that decide
whether a run survives are pinned here: how long the Bash call may take, and
how free text reaches the companion without the shell interpreting it."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_ROOT = REPO_ROOT / "plugins" / "agy"
COMMANDS_DIR = PLUGIN_ROOT / "commands"
COMPANION = PLUGIN_ROOT / "scripts" / "agy_companion.py"

# Everything a shell would mangle or execute in an unquoted argument.
_HOSTILE_TEXT = "fix \"it\" & don't run `touch pwned` or $(touch pwned) in $HOME; --model x\nline two"

_RECORDING_AGY = """#!{python}
import json, os, sys
with open(os.environ["AGY_RECORD"], "w") as f:
    json.dump(sys.argv[1:], f)
print("done")
"""


def _doc(name):
    return (COMMANDS_DIR / name).read_text(encoding="utf-8")


class CommandDocTest(unittest.TestCase):
    def test_blocking_commands_raise_the_bash_timeout(self):
        # The Bash tool defaults to 120s; the companion waits up to 300s.
        for name in ("review.md", "adversarial-review.md", "advise.md"):
            with self.subTest(name):
                self.assertIn("timeout: 600000", _doc(name))
                self.assertIn("run_in_background: true", _doc(name))

    def test_delegate_runs_the_companion_as_a_background_bash_task(self):
        text = _doc("delegate.md")
        self.assertIn("run_in_background: true", text)
        self.assertIn('agy_companion.py" delegate', text)
        self.assertNotIn("Agent", text)

    def test_free_text_goes_through_a_quoted_heredoc(self):
        self.assertIn("- <<'AGY_TASK'", _doc("delegate.md"))
        self.assertIn("- <<'AGY_FOCUS'", _doc("adversarial-review.md"))
        for name in ("delegate.md", "adversarial-review.md"):
            self.assertIn("pick another delimiter", " ".join(_doc(name).split()))
            for line in _doc(name).splitlines():
                if "agy_companion.py" in line:
                    self.assertNotIn("$ARGUMENTS", line)

    def test_plugin_ships_no_claude_subagent(self):
        self.assertFalse((PLUGIN_ROOT / "agents").exists())


class FreeTextOnStdinTest(unittest.TestCase):
    """`-` reads the text from stdin, through a real shell and a real heredoc."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.repo = root / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        (self.repo / "new.py").write_text("x = 1\n", encoding="utf-8")
        bin_dir = root / "bin"
        bin_dir.mkdir()
        agy = bin_dir / "agy"
        agy.write_text(_RECORDING_AGY.format(python=sys.executable), encoding="utf-8")
        agy.chmod(0o755)
        self.record = root / "argv.json"
        self.env = dict(
            os.environ,
            PATH="{}{}{}".format(bin_dir, os.pathsep, os.environ["PATH"]),
            AGY_RECORD=str(self.record),
            AGY_COMPANION_DATA=str(root / "data"),
        )

    def _shell(self, args, text):
        script = "'{}' '{}' {} - <<'AGY_TEXT'\n{}\nAGY_TEXT\n".format(
            sys.executable, COMPANION, args, text
        )
        return subprocess.run(
            ["bash", "-c", script], cwd=self.repo, env=self.env,
            capture_output=True, encoding="utf-8", timeout=30,
        )

    def test_delegate_task_reaches_agy_verbatim(self):
        result = self._shell("delegate --effort low", _HOSTILE_TEXT)
        self.assertEqual(result.returncode, 0, result.stderr)
        argv = json.loads(self.record.read_text(encoding="utf-8"))
        self.assertEqual(argv[argv.index("-p") + 1], _HOSTILE_TEXT)
        self.assertEqual(argv[argv.index("--effort") + 1], "low")
        self.assertFalse((self.repo / "pwned").exists())

    def test_empty_delegate_task_is_an_error_and_never_launches_agy(self):
        result = self._shell("delegate", "  ")
        self.assertEqual(result.returncode, 1)
        self.assertIn("task is empty", result.stderr)
        self.assertFalse(self.record.exists())

    def test_adversarial_focus_reaches_the_prompt_verbatim(self):
        result = self._shell("adversarial-review --dry-run", _HOSTILE_TEXT)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("User focus (weight this heavily): " + _HOSTILE_TEXT, result.stdout)

    def test_blank_adversarial_focus_means_no_focus(self):
        result = self._shell("adversarial-review --dry-run", "")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("User focus", result.stdout)


if __name__ == "__main__":
    unittest.main()
