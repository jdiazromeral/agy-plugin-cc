"""The eval graders must recognise the companion's real output and nothing
else. A grader that also matches its own prompt or the command doc passes a
run in which the companion failed."""
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_ROOT = REPO_ROOT / "plugins" / "agy"
EVALS_DIR = PLUGIN_ROOT / "evals"
COMPANION = PLUGIN_ROOT / "scripts" / "agy_companion.py"

# eval case -> the companion command line it exercises
_CASES = {
    "cancel": ["cancel"],
    "result": ["result"],
    "review_dry_run": ["review", "--dry-run"],
    "setup": ["setup"],
    "status": ["status"],
}


def _pattern(case):
    text = (EVALS_DIR / case / "graders" / "criteria.md").read_text(encoding="utf-8")
    # A double-quoted YAML scalar; for these patterns, the same as JSON.
    return re.compile(json.loads(re.search(r'^pattern: (".*")$', text, re.MULTILINE).group(1)))


class EvalGraderTest(unittest.TestCase):
    def test_every_case_is_covered_here(self):
        cases = {p.parent.name for p in EVALS_DIR.glob("*/prompt.md")}
        self.assertEqual(cases, set(_CASES))

    def test_grader_ignores_prompts_and_command_docs(self):
        docs = [*EVALS_DIR.glob("*/prompt.md"), *PLUGIN_ROOT.glob("commands/*.md")]
        for case in _CASES:
            for doc in docs:
                with self.subTest(case=case, doc=doc.name):
                    self.assertIsNone(_pattern(case).search(doc.read_text(encoding="utf-8")))

    def test_grader_matches_the_output_in_the_scaffolded_repo_only(self):
        for case, argv in _CASES.items():
            with self.subTest(case), tempfile.TemporaryDirectory() as tmp:
                # No agy on PATH: `setup` reports it missing, offline.
                bin_dir = Path(tmp) / "bin"
                bin_dir.mkdir()
                git = subprocess.run(["which", "git"], capture_output=True, text=True).stdout.strip()
                (bin_dir / "git").symlink_to(git)
                env = dict(os.environ, PATH="{}:/usr/bin:/bin".format(bin_dir),
                           AGY_COMPANION_DATA=str(Path(tmp) / "data"),
                           AGY_COMPANION_SESSION_ID="eval")
                work = Path(tmp) / "work"
                work.mkdir()

                def output():
                    proc = subprocess.run(
                        [sys.executable, str(COMPANION), *argv], cwd=work, env=env,
                        capture_output=True, encoding="utf-8", timeout=30,
                    )
                    return proc.stdout + proc.stderr

                if case != "setup":  # the one command that needs no repo
                    self.assertIsNone(_pattern(case).search(output()))
                    subprocess.run(["bash", str(EVALS_DIR / case / "scaffold.sh")],
                                   cwd=work, env=env, check=True)
                self.assertRegex(output(), _pattern(case))


if __name__ == "__main__":
    unittest.main()
