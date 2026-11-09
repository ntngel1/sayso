import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

from sayso import respond, rounds, serve


class FakeClaude:

    def __init__(self, inputs, answer=True, code=0):
        self.inputs, self.answer, self.code, self.calls = inputs, answer, code, []

    def __call__(self, command, **kwargs):
        self.calls.append((command, kwargs))
        number = int(command[2].split("раунд ")[1].split()[0])
        if self.answer:
            rounds.write_json(rounds.rounds_dir(self.inputs) / f"{number}-response.json", {"round": number, "items": []})
        return subprocess.CompletedProcess(command, self.code, stdout="готово\n", stderr="" if self.code == 0 else "сломалось\n")


class RespondTest(unittest.TestCase):

    def setUp(self):
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.inputs = self.root / "pack"
        self.inputs.mkdir()
        (self.inputs / "pack.yaml").write_text(yaml.safe_dump({"repo": str(self.repo), "title": "KO-1"}))
        self.options = argparse.Namespace(permission_mode="acceptEdits", allowed_tools="", plugin_dir="", timeout=60)

    def ask(self):
        return rounds.create_round(self.inputs, [{"id": "C-1"}], "abc", kind="question")

    def once(self, run):
        with contextlib.redirect_stdout(io.StringIO()):
            return respond.respond_once(self.inputs, self.options, run)

    def main(self, run, *flags):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = respond.main(["--inputs", str(self.inputs), *flags], run=run)
        self.output = out.getvalue()
        return code

    def saved(self):
        return yaml.safe_load((self.inputs / "pack.yaml").read_text())

    def test_first_run_creates_session_and_saves_it_in_pack_yaml(self):
        number = self.ask()
        claude = FakeClaude(self.inputs)

        self.once(claude)

        command, kwargs = claude.calls[0]
        self.assertEqual(command[3:5], ["--session-id", self.saved()["session"]])
        self.assertIn(f"rounds/{number}-response.json", command[2])
        self.assertEqual((kwargs["cwd"], kwargs["timeout"]), (self.repo, 60))
        self.assertEqual(self.saved()["title"], "KO-1")

    def test_second_run_resumes_saved_session(self):
        claude = FakeClaude(self.inputs)
        self.ask()
        self.once(claude)
        session = self.saved()["session"]
        self.ask()

        self.once(claude)

        self.assertEqual(claude.calls[1][0][3:5], ["--resume", session])

    def test_pack_without_pack_yaml_keeps_session_in_respond_yaml_and_runs_in_git_root(self):
        (self.inputs / "pack.yaml").unlink()
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        self.ask()
        claude = FakeClaude(self.inputs)

        self.once(claude)

        self.assertTrue(yaml.safe_load((self.inputs / "respond.yaml").read_text())["session"])
        self.assertEqual(claude.calls[0][1]["cwd"].resolve(), self.root.resolve())

    def test_pack_outside_repo_is_added_as_working_dir(self):
        self.ask()
        claude = FakeClaude(self.inputs)

        self.once(claude)

        command = claude.calls[0][0]
        self.assertEqual(command[command.index("--add-dir") + 1], str(self.inputs))

    def test_answered_round_is_not_taken_again(self):
        number = self.ask()
        claude = FakeClaude(self.inputs)

        self.assertEqual(self.once(claude), (number, None))

        self.assertIsNone(self.once(claude))
        self.assertEqual(rounds.open_rounds(self.inputs), [])
        self.assertTrue((rounds.rounds_dir(self.inputs) / f"{number}-claim.json").exists())

    def test_failed_command_releases_claim_and_writes_failure(self):
        number = self.ask()

        code = self.main(FakeClaude(self.inputs, answer=False, code=2), "--once")

        failure = json.loads((self.inputs / serve.RESPOND_FAILURE).read_text())
        self.assertEqual(code, 1)
        self.assertEqual(failure["round"], number)
        self.assertIn("сломалось", failure["error"])
        self.assertFalse((rounds.rounds_dir(self.inputs) / f"{number}-claim.json").exists())
        self.assertIn("ошибка", (self.inputs / "respond.log").read_text())

    def test_finished_turn_without_response_is_a_failure(self):
        number = self.ask()

        self.assertEqual(self.main(FakeClaude(self.inputs, answer=False), "--once"), 1)

        self.assertIn(f"rounds/{number}-response.json", json.loads((self.inputs / serve.RESPOND_FAILURE).read_text())["error"])

    def test_round_from_failure_file_is_skipped(self):
        failed = self.ask()
        rounds.write_json(self.inputs / serve.RESPOND_FAILURE, {"round": failed, "at": "", "error": "x"})
        later = self.ask()
        claude = FakeClaude(self.inputs)

        self.assertEqual(self.once(claude), (later, None))

        self.assertIsNone(self.once(claude))
        self.assertEqual(len(claude.calls), 1)

    def test_live_lock_blocks_second_responder(self):
        parent = os.getppid()
        (self.inputs / "respond.lock").write_text(str(parent))
        self.ask()
        claude = FakeClaude(self.inputs)

        self.assertEqual(self.main(claude), 1)

        self.assertEqual(claude.calls, [])
        self.assertIn(f"pid {parent}", self.output)
        self.assertEqual((self.inputs / "respond.lock").read_text(), str(parent))

    def test_dead_lock_is_taken_over_and_dropped_on_exit(self):
        dead = subprocess.Popen(["true"])
        dead.wait()
        (self.inputs / "respond.lock").write_text(str(dead.pid))

        self.assertEqual(self.main(FakeClaude(self.inputs)), 0)

        self.assertFalse((self.inputs / "respond.lock").exists())

    def test_live_foreign_claim_is_not_taken(self):
        number = self.ask()
        rounds.claim_round(self.inputs, number, "терминальная сессия")
        claude = FakeClaude(self.inputs)

        self.assertIsNone(self.once(claude))

        self.assertEqual(claude.calls, [])
        self.assertEqual(rounds.read_complete_json(rounds.rounds_dir(self.inputs) / f"{number}-claim.json")["by"], "терминальная сессия")

    def test_allowed_tools_and_plugin_dir_are_passed_with_tools_last(self):
        self.ask()
        self.options.allowed_tools, self.options.plugin_dir = "Bash(sayso *) Edit", "/plugins/sayso"
        claude = FakeClaude(self.inputs)

        self.once(claude)

        command = claude.calls[0][0]
        self.assertEqual(command[-2:], ["--allowedTools", "Bash(sayso *) Edit"])
        self.assertEqual(command[command.index("--plugin-dir") + 1], "/plugins/sayso")
        self.assertEqual(command[command.index("--permission-mode") + 1], "acceptEdits")


if __name__ == "__main__":
    unittest.main()
