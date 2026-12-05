import contextlib
import io
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from sayso import safe_rebase


class SafeRebaseTests(unittest.TestCase):

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Test User")
        self.git("config", "user.email", "test@example.org")
        self.commit("base", {"base.txt": "base\n", "task/approvals.yaml": "[]\n",
                             "task/pins.yaml": "[]\n", "task/waivers.yaml": "[]\n",
                             "task/verdicts.json": "{}\n"})
        self.git("switch", "-q", "-c", "feature")
        self.original = self.commit("feature", {"feature.txt": "feature\n"})

    def git(self, *args, repo=None):
        return subprocess.run(["git", "-C", repo or self.root, *args], capture_output=True,
                              text=True, check=True).stdout.strip()

    def commit(self, message, files):
        for name, content in files.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        self.git("add", "-A")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def advance_main(self, files):
        self.git("switch", "-q", "main")
        upstream = self.commit("advance main", files)
        self.git("switch", "-q", "feature")
        return upstream

    def run_rebase(self, *flags):
        with (
            contextlib.chdir(self.root),
            contextlib.redirect_stdout(io.StringIO()) as out,
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            code = safe_rebase.main(["main", *flags], "sayso safe-rebase")
        return code, out.getvalue() + err.getvalue()

    def assert_feature(self, commit, status=""):
        self.assertEqual(self.git("symbolic-ref", "HEAD"), "refs/heads/feature")
        self.assertEqual(self.git("rev-parse", "HEAD"), commit)
        self.assertEqual(self.git("status", "--porcelain"), status)

    def test_applies_the_exact_commit_prepared_in_the_temporary_copy(self):
        upstream = self.advance_main({"base.txt": "upstream\n"})
        prepared = []
        git = safe_rebase.git

        def record_rebase(repo, *args):
            result = git(repo, *args)
            if args[0] == "rebase":
                self.assertEqual(self.git("rev-parse", "HEAD"), self.original)
                prepared.append(self.git("rev-parse", "HEAD", repo=repo))
            return result

        with patch.object(safe_rebase, "git", side_effect=record_rebase):
            code, output = self.run_rebase()

        self.assertEqual(code, 0, output)
        self.assertEqual(len(prepared), 1)
        self.assert_feature(prepared[0])
        self.assertEqual(self.git("rev-parse", "HEAD^"), upstream)
        self.assertEqual((self.root / "base.txt").read_text(), "upstream\n")
        self.assertEqual((self.root / "feature.txt").read_text(), "feature\n")
        self.assertEqual((self.root / "task/approvals.yaml").read_text(), "[]\n")

    def test_check_keeps_the_branch_and_worktree_at_the_original_commit(self):
        self.advance_main({"base.txt": "upstream\n"})

        code, output = self.run_rebase("--check")

        self.assertEqual(code, 0, output)
        self.assert_feature(self.original)
        self.assertEqual((self.root / "base.txt").read_text(), "base\n")

    def test_conflict_leaves_feature_clean_and_ready_for_git_operations(self):
        self.advance_main({"feature.txt": "upstream\n"})

        code, output = self.run_rebase()

        self.assertEqual(code, 1, output)
        self.assertIn("feature.txt", output)
        self.assert_feature(self.original)
        self.assertEqual((self.root / "feature.txt").read_text(), "feature\n")
        for name in ("rebase-apply", "rebase-merge"):
            self.assertFalse((self.root / self.git("rev-parse", "--git-path", name)).exists())

    def test_refuses_changes_to_protected_files_even_without_conflicts(self):
        changed = {"task/approvals.yaml": "[approved]\n", "task/pins.yaml": "[pinned]\n",
                   "task/waivers.yaml": "[waived]\n", "task/verdicts.json": '{"approved": true}\n'}
        original = {name: (self.root / name).read_bytes() for name in changed}
        self.advance_main(changed)

        code, output = self.run_rebase()

        self.assertEqual(code, 1, output)
        self.assert_feature(self.original)
        for name in changed:
            with self.subTest(path=name):
                self.assertIn(name, output)
                self.assertEqual((self.root / name).read_bytes(), original[name])

    def test_preserves_an_ignored_file_when_upstream_adds_the_same_path(self):
        self.advance_main({"generated.txt": "upstream\n"})
        (self.root / ".git/info/exclude").write_text("generated.txt\n")
        (self.root / "generated.txt").write_text("local\n")

        code, output = self.run_rebase()

        self.assertEqual(code, 1, output)
        self.assertIn("generated.txt", output)
        self.assert_feature(self.original)
        self.assertEqual((self.root / "generated.txt").read_text(), "local\n")

    def test_refuses_a_dirty_worktree_and_preserves_staged_and_untracked_files(self):
        self.advance_main({"base.txt": "upstream\n"})
        (self.root / "feature.txt").write_text("staged\n")
        self.git("add", "feature.txt")
        (self.root / "feature.txt").write_text("unstaged\n")
        (self.root / "untracked.txt").write_text("untracked\n")

        code, output = self.run_rebase()

        self.assertEqual(code, 1, output)
        self.assert_feature(self.original, "MM feature.txt\n?? untracked.txt")
        self.assertEqual(self.git("show", ":feature.txt"), "staged")
        self.assertEqual((self.root / "feature.txt").read_text(), "unstaged\n")
        self.assertEqual((self.root / "untracked.txt").read_text(), "untracked\n")


if __name__ == "__main__":
    unittest.main()
