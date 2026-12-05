import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml

HOOK = Path(__file__).parent.parent / "src" / "sayso" / "hooks" / "stop_gate.py"
FAKE_SAYSO = """#!/bin/sh
if [ "$1 $2 $4" = "status --pack --json" ]; then
    cat "$(dirname "$0")/status.json"
    exit $?
fi
draft="$(dirname "$0")/draft.json"
cat "$draft"
grep -Fq '"errors": []' "$draft"
"""


class StopHookTests(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        self.repo, self.home, self.bin = base / "repo", base / "home", base / "bin"
        for path in (self.repo, self.home, self.bin):
            path.mkdir()
        self.head = "a" * 40
        self.pack = self.repo / "local" / "review-pack" / "ko-1"
        self.pack.mkdir(parents=True)
        (self.pack / "pack.json").write_text(json.dumps({"title": "KO-1", "head": self.head[:9], "task": True}))
        (self.repo / "spec" / "changes" / "KO-1").mkdir(parents=True)
        self.saved = {"spec": str(self.repo / "spec" / "changes" / "KO-1"), "journal": str(self.repo / "journal.yaml"), "repo": str(self.repo),
                 "mutations": "", "title": "KO-1: возврат", "subtitle": "", "out": str(self.pack), "head": self.head}
        self.write_args(self.pack, self.saved)
        sayso = self.bin / "sayso"
        sayso.write_text(FAKE_SAYSO)
        sayso.chmod(0o755)
        (self.bin / "draft.json").write_text('{"errors": [], "warnings": []}')
        self.status()

    def write_args(self, pack, saved):
        (pack / "pack.yaml").write_text(yaml.safe_dump(saved, allow_unicode=True, sort_keys=False, width=1000))

    def status(self, **pack):
        facts = {"spec": self.saved["spec"], "pack": {"path": str(self.pack), "repo": str(self.repo), "head": self.head, "worktree_head": self.head,
                                                      "behind": False, "stale_items": [], "open_rounds": [], "unread_answers": 0, **pack},
                 "gate": {"verdict": "fail", "total": 3, "debt": {}}}
        (self.bin / "status.json").write_text(json.dumps(facts))

    def run_hook(self, active=False, with_sayso=True):
        return self.run_hook_with_errors(active, with_sayso)[:2]

    def run_hook_with_errors(self, active=False, with_sayso=True, codex=False, dsh=False):
        event = {"hook_event_name": "Stop", "cwd": str(self.repo), "stop_hook_active": active, "session_id": "s-1"}
        path = os.pathsep.join([*([str(self.bin)] if with_sayso else []), "/usr/bin", "/bin"])
        env = {"PATH": path, "HOME": str(self.home), "REVIEW_PACK_HOME": str(self.home)}
        if codex or dsh:
            command = [sys.executable, "-m", "sayso.cli", "hook", "stop", "--codex" if codex else "--dsh"]
        else:
            command = [sys.executable, str(HOOK)]
        result = subprocess.run(command, input=json.dumps(event), capture_output=True, text=True, env=env)
        return result.returncode, json.loads(result.stdout) if result.stdout.strip() else None, result.stderr

    def pack_behind(self):
        self.status(behind=True, worktree_head="f" * 40)

    def test_active_stop_hook_stays_silent(self):
        self.pack_behind()

        self.assertEqual(self.run_hook(active=True), (0, None))

    def test_repository_without_packs_stays_silent(self):
        shutil.rmtree(self.repo / "local")
        self.pack_behind()

        self.assertEqual(self.run_hook(), (0, None))

    def test_pack_behind_head_blocks_with_rebuild_and_debt_context(self):
        self.pack_behind()

        code, output = self.run_hook()

        self.assertEqual(code, 0)
        self.assertEqual(output["decision"], "block")
        self.assertIn(f"{self.pack}: собран не на голове worktree ({self.head[:9]}, а HEAD fffffffff), пересобери: `sayso rebuild {self.pack}`",
                      output["reason"])
        self.assertIn("долг: 3 (fail)", output["reason"])

    def test_codex_stop_requests_continuation_for_stale_pack(self):
        self.pack_behind()

        code, output, error = self.run_hook_with_errors(codex=True)

        self.assertEqual(code, 0, error)
        self.assertEqual(output["decision"], "block")
        self.assertIn("sayso rebuild", output["reason"])

    def test_codex_continuation_does_not_loop_stop_hook(self):
        self.pack_behind()

        code, output, error = self.run_hook_with_errors(active=True, codex=True)

        self.assertEqual((code, output), (0, None), error)

    def test_failed_check_of_the_last_answer_blocks_with_its_problems(self):
        self.status(last_answer={"round": 7, "problems": ["мутации не прогонялись (2): S-1-1, S-1-2 — `sayso mutations`"]})

        _, output = self.run_hook()

        self.assertEqual(output["decision"], "block")
        self.assertIn(f"{self.pack}: ответ на раунд 7 не проходит `sayso rounds check`: мутации не прогонялись (2): S-1-1, S-1-2", output["reason"])

    def test_clean_last_answer_stays_silent(self):
        self.status(last_answer={"round": 7, "problems": []})

        self.assertEqual(self.run_hook(), (0, None))

    def test_unanswered_round_nobody_listens_to_blocks_with_wait_command(self):
        self.status(open_rounds=[4], unclaimed_rounds=[4], listening=False, responder=False)

        _, output = self.run_hook()

        self.assertEqual(output["decision"], "block")
        self.assertIn(f"{self.pack}: пачка 4 ждёт ответа: разбери её или запусти ожидание в фоне "
                      f"`sayso rounds pending --inputs {self.pack} --by <ветка> --wait 86400`", output["reason"])

    def test_unanswered_round_with_listening_session_or_running_responder_stays_silent(self):
        self.status(open_rounds=[4], unclaimed_rounds=[4], listening=True, responder=False)
        listened = self.run_hook()
        self.status(open_rounds=[4], unclaimed_rounds=[4], listening=False, responder=True)

        self.assertEqual((listened, self.run_hook()), ((0, None), (0, None)))

    def test_own_pack_that_went_through_the_page_blocks_until_the_session_listens(self):
        self.status(rounds=3, open_rounds=[], session="s-1", listening=False, responder=False)

        _, output = self.run_hook()

        self.assertEqual(output["decision"], "block")
        self.assertIn(f"{self.pack}: страницу никто не слушает", output["reason"])

    def test_listening_session_foreign_pack_and_pack_without_rounds_stay_silent(self):
        cases = [dict(rounds=3, session="s-1", listening=True), dict(rounds=3, session="s-2"), dict(rounds=0, session="s-1"),
                 dict(rounds=3, session="s-1", responder=True)]
        results = []
        for case in cases:
            self.status(open_rounds=[], **case)
            results.append(self.run_hook())

        self.assertEqual(results, [(0, None)] * 4)

    def test_round_taken_by_a_session_stays_silent(self):
        self.status(open_rounds=[4], unclaimed_rounds=[], listening=False, responder=False)

        self.assertEqual(self.run_hook(), (0, None))

    def test_stale_items_of_task_pack_block_with_their_ids(self):
        self.status(stale_items=["C-1", "D-2"])

        _, output = self.run_hook()

        self.assertEqual(output["decision"], "block")
        self.assertIn(f"{self.pack}: пункты устарели: C-1, D-2, перепроверь их и пересобери: `sayso rebuild {self.pack}`", output["reason"])

    def test_draft_errors_of_spec_block_with_first_three(self):
        errors = [{"where": f"scenarios.yaml:S-1-{index}", "message": "new без негативного брата"} for index in range(1, 5)]
        (self.bin / "draft.json").write_text(json.dumps({"errors": errors, "warnings": []}))

        _, output = self.run_hook()

        self.assertEqual(output["decision"], "block")
        self.assertIn(f"{self.pack}: черновик спеки с ошибками (4): scenarios.yaml:S-1-1: new без негативного брата; "
                      "scenarios.yaml:S-1-2: new без негативного брата; scenarios.yaml:S-1-3: new без негативного брата; "
                      f"исправь и пересобери `sayso rebuild {self.pack}`", output["reason"])
        self.assertIn("долг: 3 (fail)", output["reason"])

    def test_unproven_high_tests_of_a_task_without_rounds_block(self):
        self.status(rounds=0, unproven={"mutations": ["S-1-1"], "judge": ["S-1-2"]})

        _, output = self.run_hook()

        self.assertEqual(output["decision"], "block")
        self.assertIn(f"{self.pack}: тесты high без доказательства (2): S-1-1, S-1-2 — прогони мутации", output["reason"])

    def test_unproven_high_tests_of_a_task_with_rounds_are_left_to_the_round_check(self):
        self.status(rounds=3, unproven={"mutations": ["S-1-1"], "judge": []})

        self.assertEqual(self.run_hook(), (0, None))

    def test_task_pack_in_local_sayso_is_checked(self):
        pack = self.repo / "local" / "sayso" / "KO-2"
        pack.mkdir(parents=True)
        (pack / "pack.json").write_text(json.dumps({"head": self.head, "task": True}))
        self.write_args(pack, self.saved)
        shutil.rmtree(self.pack)
        self.status(stale_items=["C-7"])

        _, output = self.run_hook()

        self.assertIn(f"{pack}: пункты устарели: C-7", output["reason"])

    def test_fresh_pack_stays_silent(self):
        self.assertEqual(self.run_hook(), (0, None))

    def test_registered_task_pack_outside_local_is_checked(self):
        pack = self.repo / "review" / "ko-2"
        pack.mkdir(parents=True)
        (pack / "pack.json").write_text(json.dumps({"head": self.head}))
        self.write_args(pack, self.saved)
        shutil.rmtree(self.pack)
        (self.home / "packs.json").write_text(json.dumps({"ko-2": {"inputs": str(pack)}}))
        self.status(stale_items=["C-7"])

        _, output = self.run_hook()

        self.assertIn(f"{pack}: пункты устарели: C-7", output["reason"])

    def test_pack_without_pack_yaml_stays_silent_on_stale_items(self):
        (self.pack / "pack.yaml").unlink()
        self.status(stale_items=["C-1"])

        self.assertEqual(self.run_hook(), (0, None))

    def test_task_pack_of_other_worktree_stays_silent(self):
        self.write_args(self.pack, {**self.saved, "repo": str(self.home)})
        (self.bin / "sayso").write_text("#!/bin/sh\necho 'broken worktree' >&2\nexit 2\n")

        self.assertEqual(self.run_hook(), (0, None))

    def test_archived_spec_stays_silent(self):
        (self.repo / "spec" / "changes" / "KO-1").rmdir()
        (self.bin / "sayso").write_text("#!/bin/sh\necho 'missing spec' >&2\nexit 2\n")

        code, output, errors = self.run_hook_with_errors()

        self.assertEqual((code, output, errors), (0, None, ""))

    def test_missing_sayso_is_reported_for_an_active_pack(self):
        code, output = self.run_hook(with_sayso=False)

        self.assertEqual(code, 0)
        self.assertNotIn("decision", output)
        self.assertIn("sayso", output["systemMessage"])

    def test_active_pack_status_failure_is_reported_without_blocking(self):
        (self.bin / "sayso").write_text("#!/bin/sh\necho 'status: повреждён индекс Git' >&2\nexit 2\n")

        code, output, errors = self.run_hook_with_errors(codex=True)

        self.assertEqual((code, errors), (0, ""))
        self.assertNotIn("decision", output)
        self.assertIn(f"{self.pack}: не удалось проверить пакет: status: повреждён индекс Git", output["systemMessage"])

    def test_draft_validator_failure_preserves_status_findings(self):
        self.pack_behind()
        (self.bin / "draft.json").write_text("not json")

        code, output = self.run_hook()

        self.assertEqual(code, 0)
        self.assertEqual(output["decision"], "block")
        self.assertIn("sayso rebuild", output["reason"])
        self.assertIn(f"{self.pack}: не удалось проверить черновик:", output["systemMessage"])

    def test_dsh_stop_exposes_validator_failure_in_hook_log(self):
        (self.bin / "draft.json").write_text("not json")

        code, output, error = self.run_hook_with_errors(dsh=True)

        self.assertEqual((code, output), (0, None))
        self.assertIn(f"{self.pack}: не удалось проверить черновик:", error)

    def test_status_failure_does_not_skip_other_packs(self):
        other = self.pack.parent / "ko-2"
        shutil.copytree(self.pack, other)
        self.pack_behind()
        (self.bin / "sayso").write_text("#!/bin/sh\n" + f'if [ "$3" = "{self.pack}" ]; then echo "boom" >&2; exit 3; fi\n'
                                       + FAKE_SAYSO.partition("\n")[2])

        _, output = self.run_hook()

        self.assertIn(f"{self.pack}: не удалось проверить пакет: boom", output["systemMessage"])
        self.assertIn(f"{other}: собран не на голове worktree", output["reason"])

    def test_hook_asks_status_once_per_pack(self):
        (self.bin / "sayso").write_text(f"#!/bin/sh\necho \"$@\" >> {self.bin / 'calls.txt'}\n" + FAKE_SAYSO.partition("\n")[2])
        self.pack_behind()

        self.run_hook()

        self.assertEqual((self.bin / "calls.txt").read_text(), f"status --pack {self.pack} --json\nvalidate draft --spec {self.saved['spec']} --json\n")

    def test_opencode_receives_validator_failure(self):
        (self.bin / "draft.json").write_text("not json")
        env = {**os.environ, "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}", "REVIEW_PACK_HOME": str(self.home)}
        event = {"cwd": str(self.repo)}

        result = subprocess.run([sys.executable, "-m", "sayso.cli", "hook", "stop", "--opencode"],
                                input=json.dumps(event), capture_output=True, text=True, env=env)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"{self.pack}: не удалось проверить черновик:", json.loads(result.stdout)["context"])


if __name__ == "__main__":
    unittest.main()
