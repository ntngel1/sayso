import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml

HOOK = Path(__file__).parent.parent / "plugin" / "hooks" / "stop_gate.py"
FAKE_MANDATE = """#!/bin/sh
case "$1" in
  validate) cat "$(dirname "$0")/stale.txt" ;;
  gate) cat "$(dirname "$0")/gate.json"; exit 1 ;;
esac
"""


class StopHookTests(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        self.repo, self.home, self.bin = base / "repo", base / "home", base / "bin"
        for path in (self.repo, self.home, self.bin):
            path.mkdir()
        self.git("init", "-q")
        (self.repo / "a.txt").write_text("a\n")
        self.git("add", ".")
        self.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
        self.head = self.git("rev-parse", "HEAD").strip()
        self.pack = self.repo / "local" / "review-pack" / "ko-1"
        self.pack.mkdir(parents=True)
        (self.pack / "pack.json").write_text(json.dumps({"title": "KO-1", "head": self.head[:9], "task": True}))
        (self.repo / "spec" / "changes" / "KO-1").mkdir(parents=True)
        self.saved = {"spec": str(self.repo / "spec" / "changes" / "KO-1"), "journal": str(self.repo / "journal.yaml"), "repo": str(self.repo),
                 "mutations": "", "title": "KO-1: возврат", "subtitle": "", "out": str(self.pack), "head": self.head}
        self.write_args(self.pack, self.saved)
        mandate = self.bin / "mandate"
        mandate.write_text(FAKE_MANDATE)
        mandate.chmod(0o755)
        self.stale("Код пунктов после разбора не менялся")
        (self.bin / "gate.json").write_text(json.dumps({"verdict": "fail", "total": 3, "debt": {}, "waived": []}))

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], capture_output=True, text=True, check=True).stdout

    def write_args(self, pack, saved):
        (pack / "pack.yaml").write_text(yaml.safe_dump(saved, allow_unicode=True, sort_keys=False, width=1000))

    def stale(self, *lines):
        (self.bin / "stale.txt").write_text("\n".join(lines) + "\n")

    def run_hook(self, active=False, with_mandate=True):
        return self.run_hook_with_errors(active, with_mandate)[:2]

    def run_hook_with_errors(self, active=False, with_mandate=True):
        event = {"hook_event_name": "Stop", "cwd": str(self.repo), "stop_hook_active": active}
        path = os.pathsep.join([*([str(self.bin)] if with_mandate else []), str(Path(shutil.which("git")).parent), "/usr/bin", "/bin"])
        env = {"PATH": path, "HOME": str(self.home), "REVIEW_PACK_HOME": str(self.home)}
        result = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(event), capture_output=True, text=True, env=env)
        return result.returncode, json.loads(result.stdout) if result.stdout.strip() else None, result.stderr

    def advance_head(self):
        (self.repo / "a.txt").write_text("b\n")
        self.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "next")

    def test_active_stop_hook_stays_silent(self):
        self.advance_head()

        self.assertEqual(self.run_hook(active=True), (0, None))

    def test_repository_without_packs_stays_silent(self):
        shutil.rmtree(self.repo / "local")
        self.advance_head()

        self.assertEqual(self.run_hook(), (0, None))

    def test_pack_behind_head_blocks_with_rebuild_and_debt_context(self):
        self.advance_head()

        code, output = self.run_hook()

        self.assertEqual(code, 0)
        self.assertEqual(output["decision"], "block")
        self.assertIn(f"mandate rebuild {self.pack}", output["reason"])
        self.assertIn("долг: 3 (fail)", output["reason"])

    def test_stale_items_of_task_pack_block_with_their_ids(self):
        self.stale("C-1: правило — a.txt", "D-2: развилка — a.txt", "Устарело пунктов: 2")

        _, output = self.run_hook()

        self.assertEqual(output["decision"], "block")
        self.assertIn(f"{self.pack}: пункты устарели: C-1, D-2, перепроверь их и пересобери: `mandate rebuild {self.pack}`", output["reason"])

    def test_fresh_pack_stays_silent(self):
        self.assertEqual(self.run_hook(), (0, None))

    def test_registered_task_pack_outside_local_is_checked(self):
        pack = self.repo / "review" / "ko-2"
        pack.mkdir(parents=True)
        (pack / "pack.json").write_text(json.dumps({"head": self.head}))
        self.write_args(pack, self.saved)
        shutil.rmtree(self.pack)
        (self.home / "packs.json").write_text(json.dumps({"ko-2": {"inputs": str(pack)}}))
        self.stale("C-7: правило — a.txt", "Устарело пунктов: 1")

        _, output = self.run_hook()

        self.assertIn(f"{pack}: пункты устарели: C-7", output["reason"])

    def test_pack_without_pack_yaml_stays_silent_on_stale_items(self):
        (self.pack / "pack.yaml").unlink()
        self.stale("C-1: правило — a.txt", "Устарело пунктов: 1")

        self.assertEqual(self.run_hook(), (0, None))

    def test_task_pack_of_other_worktree_stays_silent(self):
        self.write_args(self.pack, {**self.saved, "repo": str(self.home)})
        self.advance_head()
        self.stale("C-1: правило — a.txt", "Устарело пунктов: 1")

        self.assertEqual(self.run_hook(), (0, None))

    def test_archived_spec_stays_silent(self):
        (self.repo / "spec" / "changes" / "KO-1").rmdir()
        self.advance_head()

        code, output, errors = self.run_hook_with_errors()

        self.assertEqual((code, output, errors), (0, None, ""))

    def test_missing_mandate_stays_silent(self):
        self.advance_head()

        self.assertEqual(self.run_hook(with_mandate=False), (0, None))

    def test_failing_command_does_not_block(self):
        (self.bin / "mandate").write_text("#!/bin/sh\necho boom >&2\nexit 3\n")

        code, output = self.run_hook()

        self.assertEqual((code, output), (0, None))


if __name__ == "__main__":
    unittest.main()
