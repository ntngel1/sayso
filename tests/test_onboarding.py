import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


class OnboardingTest(unittest.TestCase):
    def test_demo_builds_page_with_real_surviving_mutation(self):
        example = Path(__file__).resolve().parents[1] / "examples" / "onboarding"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "demo"
            shutil.copytree(example, root)

            def run(*command):
                result = subprocess.run(command, cwd=root, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                return result.stdout

            def sayso(*args):
                return run(sys.executable, "-c", "from sayso.cli import main; main()", *args)

            run("git", "init", "-q")
            run("git", "add", ".")
            run("git", "-c", "user.name=Demo", "-c", "user.email=demo@example.invalid",
                "-c", "commit.gpgsign=false", "commit", "-qm", "Add onboarding demo")
            run(sys.executable, "check.py")
            evidence = root / "local" / "evidence"
            result = json.loads((evidence / "mutations.json").read_text())
            self.assertEqual(result["items"][0]["status"], "survived")
            for name in ("green.log", "mutation.log"):
                self.assertIn("Ran 1 test", (evidence / name).read_text())
                self.assertIn("OK", (evidence / name).read_text())
            self.assertIn(">= 100", (root / "discount.py").read_text())
            sayso("validate", "draft", "--spec", "spec/changes/DEMO-1")
            sayso("task-pack", "--spec", "spec/changes/DEMO-1", "--journal", "journal.yaml",
                  "--repo", ".", "--out", "local/pack", "--head", "HEAD", "--title", "Демо",
                  "--verify", "local/evidence")
            sayso("page", "--inputs", "local/pack", "--title", "Демо", "--out", "local/pack/page.html")
            self.assertTrue((root / "local/pack/page.html").is_file())
            data = (root / "local/pack/data.json").read_text()
            for item in ("D-1-1", "D-1-2", "M-1"):
                self.assertIn(item, data)
