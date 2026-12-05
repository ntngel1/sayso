from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

from sayso import rebase_remap


class RebaseRemapTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.git("init", "-q", "-b", "master")
        self.commit("base", "base.txt")
        self.git("checkout", "-q", "-b", "feature")
        self.first = self.commit("KO-1 | First", "first.txt")
        self.second = self.commit("KO-1 | Second", "second.txt")
        self.git("checkout", "-q", "master")
        self.commit("KO-2 | Other", "other.txt")
        self.git("checkout", "-q", "feature")
        self.git("branch", "before")
        self.journal = self.root / "journal.yaml"

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=self.root,
                              capture_output=True, text=True, check=True).stdout.strip()

    def commit(self, message, name):
        (self.root / name).write_text(message)
        self.git("add", name)
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def write(self, *entries):
        self.journal.write_text("# журнал\n" + yaml.safe_dump(list(entries), allow_unicode=True, sort_keys=False))

    def run_remap(self):
        return rebase_remap.main(["--journal", str(self.journal), "--old", "before", "--root", str(self.root)])

    def read(self):
        return yaml.safe_load(self.journal.read_text())

    def test_commits_point_to_moved_commits_and_comment_stays(self):
        self.write({"scenario": "S-1-1", "commits": [self.first[:9]]}, {"scenario": "S-1-2", "commits": [self.second[:9], self.first[:9]]})
        self.git("rebase", "-q", "master")
        moved = self.git("log", "--format=%H", "master..HEAD").split()

        self.run_remap()

        self.assertEqual([entry["commits"] for entry in self.read()], [[moved[1][:9]], [moved[0][:9], moved[1][:9]]])
        self.assertTrue(self.journal.read_text().startswith("# журнал\n"))

    def test_commit_dropped_by_rebase_is_left_and_reported(self):
        self.write({"scenario": "S-1-1", "commits": [self.second[:9]]})
        self.git("reset", "-q", "--hard", "HEAD~1")
        self.git("rebase", "-q", "master")

        self.run_remap()

        self.assertEqual(self.read()[0]["commits"], [self.second[:9]])

    def test_numeric_commit_prefix_stays_text_without_changing_notes(self):
        source = '- commits: [&commit abcd123, *commit, "abcd123"] # abcd123\n  note: abcd123\n'

        changed, lost = rebase_remap.remap(source, {"abcd123"}, {"abcd1234": "01234567"})

        self.assertEqual(changed, '- commits: [&commit \'0123456\', *commit, "0123456"] # abcd123\n  note: abcd123\n')
        self.assertEqual(yaml.safe_load(changed)[0]["commits"], ["0123456"] * 3)
        self.assertEqual(lost, [])

    def test_rerun_changes_nothing(self):
        self.write({"scenario": "S-1-1", "commits": [self.first[:9]]})
        self.git("rebase", "-q", "master")
        self.run_remap()
        text = self.journal.read_text()

        self.run_remap()

        self.assertEqual(self.journal.read_text(), text)


if __name__ == "__main__":
    unittest.main()
