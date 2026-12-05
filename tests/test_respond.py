import contextlib
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

import yaml

from sayso import respond, rounds, serve


class FakeClaude:
    """Подменяет subprocess.Popen: процесс завершается, когда его спросят `poll()` после `steps` проверок."""

    def __init__(self, answer=True, code=0, steps=0, stream=()):
        self.answer, self.code, self.steps, self.calls, self.running, self.most = answer, code, steps, [], 0, 0
        self.stream = list(stream)
        self.processes, self.signals = {}, []

    def __call__(self, command, **kwargs):
        self.calls.append((command, kwargs))
        process = FakeProcess(self, command, kwargs)
        self.processes[process.pid] = process
        return process

    def killpg(self, pid, sig):
        """Подменяет os.killpg: SIGTERM фейковый процесс игнорирует, гасит его только SIGKILL."""
        self.signals.append((pid, sig))
        if sig == respond.signal.SIGKILL:
            self.processes[pid].kill()


class FakeProcess:

    def __init__(self, claude, command, kwargs):
        self.claude, self.kwargs, self.left, self.returncode = claude, kwargs, claude.steps, None
        self.stream = list(claude.stream)
        self.pid = 1000 + len(claude.calls)
        prompt = command[-1] if command[0] == "codex" else command[2]
        self.inputs = Path(prompt.split("пакета ")[1].split(":")[0])
        self.number = int(prompt.split("раунд ")[1].split()[0])
        claude.running += 1
        claude.most = max(claude.most, claude.running)

    def poll(self):
        if self.returncode is not None:
            return self.returncode
        if self.left:
            self.left -= 1
            self.write(self.stream.pop(0) if self.stream else "")
            return None
        if self.claude.answer:
            rounds.write_json(rounds.rounds_dir(self.inputs) / f"{self.number}-response.json", {"round": self.number, "items": []})
        default = "готово\n" if self.claude.code == 0 else "сломалось\n"
        self.write("".join(self.stream) if self.claude.stream else default)
        self.claude.running -= 1
        self.returncode = self.claude.code
        return self.returncode

    def write(self, text):
        self.kwargs["stdout"].write(text)
        self.kwargs["stdout"].flush()

    def kill(self):
        if self.returncode is None:
            self.claude.running -= 1
            self.returncode = -9

    def wait(self, timeout=None):
        if self.returncode is None:
            raise subprocess.TimeoutExpired("claude", timeout)
        return self.returncode


def event(kind, *blocks, **fields):
    return json.dumps({"type": kind, **({"message": {"content": list(blocks)}} if blocks else {}), **fields}, ensure_ascii=False) + "\n"


def tool(name, **data):
    return {"type": "tool_use", "name": name, "input": data}


class StreamTest(unittest.TestCase):

    def test_stream_events_become_readable_actions(self):
        text = "".join([event("system", subtype="init"),
                        event("assistant", {"type": "text", "text": "Смотрю тест"}, tool("Read", file_path="/repo/src/PartialRefundSpec.scala")),
                        event("user", {"type": "tool_result", "content": "..."}),
                        event("assistant", tool("Bash", command="sayso rounds check --inputs /very/long/path/to/pack --round 12 && git status --short --branch")),
                        "не json\n",
                        event("assistant", tool("Agent", description="разобрать сценарий"), tool("Edit", file_path="/repo/a/B.scala"),
                              tool("Grep", pattern="refund"), tool("Skill", skill="review-pack"), tool("WebFetch", url="x")),
                        event("assistant", {"type": "text", "text": "Готово, отвечаю"}),
                        event("result", subtype="success", result="Ответ записан", is_error=False)])

        actions = [action for item in respond.parse_events(text) for action in respond.event_actions(item)]

        self.assertEqual(actions, ["читает PartialRefundSpec.scala",
                                   "запускает sayso rounds check --inputs /very/long/path/to/pack --round 12 && git ",
                                   "запустил помощника: разобрать сценарий", "правит B.scala", "ищет refund", "скилл review-pack",
                                   "WebFetch", "пишет…"])


class RespondTest(unittest.TestCase):

    def setUp(self):
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.registry = self.root / "home" / "packs.json"
        self.inputs = self.pack("pack")
        self.options = respond.argparse.Namespace(permission_mode="acceptEdits", allowed_tools="", plugin_dir="", timeout=60, implement_timeout=60,
                                                  file=self.registry.parent / "respond.json")
        self.real_plugin_dir = respond.installed_plugin_dir
        self.enterContext(unittest.mock.patch.object(respond, "installed_plugin_dir", return_value=()))

    def pack(self, name):
        inputs = self.root / name
        inputs.mkdir()
        (inputs / "pack.yaml").write_text(yaml.safe_dump({"repo": str(self.repo), "title": "KO-1"}))
        serve.register(self.registry, inputs)
        return inputs

    def ask(self, inputs=None):
        return rounds.create_round(inputs or self.inputs, [{"id": "C-1"}], "abc", kind="question")

    def step(self, claude, state=None, packs=None):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            job = respond.step(packs or {"pack": self.inputs}, self.options, {} if state is None else state, claude)
        self.output = out.getvalue()
        return job

    def once(self, claude):
        with contextlib.redirect_stdout(io.StringIO()):
            return respond.respond_once({"pack": self.inputs}, self.options, {}, claude)

    def main(self, claude, *flags):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = respond.main([*flags, "--registry", str(self.registry)], popen=claude)
        self.output = out.getvalue()
        return code

    def saved(self, inputs=None):
        return yaml.safe_load(((inputs or self.inputs) / "pack.yaml").read_text())

    def test_first_run_creates_session_and_saves_it_in_pack_yaml(self):
        number = self.ask()
        claude = FakeClaude()

        self.once(claude)

        command, kwargs = claude.calls[0]
        self.assertEqual(command[3:5], ["--session-id", self.saved()["session"]])
        self.assertIn(f"rounds/{number}-response.json", command[2])
        self.assertEqual(kwargs["cwd"], self.repo)
        self.assertEqual(self.saved()["title"], "KO-1")

    def test_second_run_resumes_saved_session(self):
        claude = FakeClaude()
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
        claude = FakeClaude()

        self.once(claude)

        self.assertTrue(yaml.safe_load((self.inputs / "respond.yaml").read_text())["session"])
        self.assertEqual(claude.calls[0][1]["cwd"].resolve(), self.root.resolve())

    def test_pack_outside_repo_is_added_as_working_dir(self):
        self.ask()
        claude = FakeClaude()

        self.once(claude)

        command = claude.calls[0][0]
        self.assertEqual(command[command.index("--add-dir") + 1], str(self.inputs))

    def test_neighbour_worktrees_of_the_pack_are_added_as_working_dirs(self):
        (self.inputs / "pack.yaml").write_text(yaml.safe_dump({**self.saved(), "repo_extra": "admin=/work/admin@abc1234,front=/work/front"}))
        self.ask()
        claude = FakeClaude()

        self.once(claude)

        command = claude.calls[0][0]
        added = [command[i + 1] for i, arg in enumerate(command) if arg == "--add-dir"]
        self.assertEqual(added[-2:], ["/work/admin", "/work/front"])

    def test_implement_round_is_handed_to_responder_with_its_skill_section(self):
        number = rounds.create_round(self.inputs, [], "abc", kind="implement", note="без миграций")
        claude = FakeClaude()

        self.once(claude)

        self.assertIn(f"раунд {number}", claude.calls[0][0][2])
        self.assertIn("«Работа по подписанному»", claude.calls[0][0][2])

    def test_answered_round_is_not_taken_again(self):
        number = self.ask()
        claude = FakeClaude()

        self.assertEqual(self.once(claude)["number"], number)

        self.assertIsNone(self.once(claude))
        self.assertEqual(rounds.open_rounds(self.inputs), [])
        self.assertTrue((rounds.rounds_dir(self.inputs) / f"{number}-claim.json").exists())

    def test_failed_command_releases_claim_and_writes_failure(self):
        number = self.ask()

        code = self.main(FakeClaude(answer=False, code=2), "--inputs", str(self.inputs), "--once")

        failure = json.loads((self.inputs / serve.RESPOND_FAILURE).read_text())
        self.assertEqual(code, 1)
        self.assertEqual(failure["round"], number)
        self.assertIn("сломалось", failure["error"])
        self.assertFalse((rounds.rounds_dir(self.inputs) / f"{number}-claim.json").exists())
        self.assertIn("ошибка", (self.inputs / "respond.log").read_text())

    def test_finished_turn_without_response_is_a_failure(self):
        number = self.ask()

        self.assertEqual(self.main(FakeClaude(answer=False), "--inputs", str(self.inputs)), 1)

        self.assertIn(f"rounds/{number}-response.json", json.loads((self.inputs / serve.RESPOND_FAILURE).read_text())["error"])

    def test_implement_round_gets_its_own_longer_timeout(self):
        self.options.implement_timeout = 600
        work = rounds.create_round(self.inputs, [], "abc", kind="implement")
        question = self.ask()

        self.assertEqual([respond.round_timeout(self.inputs, number, self.options) for number in (question, work)], [60, 600])

    def test_long_implement_remains_claimed_until_the_configured_timeout(self):
        rounds.write_json(self.options.file, {"implement_timeout": 3 * 3600})
        number = rounds.create_round(self.inputs, [], "abc", kind="implement")
        with mock.patch.object(rounds.time, "time", return_value=1000):
            job = self.step(FakeClaude(steps=5))
        self.addCleanup(job["output"].close)
        later = 1000 + rounds.CLAIM_TTL_SECONDS + 1

        self.assertFalse(rounds.claim_round(self.inputs, number, "terminal", now=later))
        self.assertEqual(serve.claimed_round(self.inputs, now=later), number)
        self.assertTrue(rounds.claim_round(self.inputs, number, "terminal", now=job["claim"]["expires_at"]))

    def test_late_responder_failure_keeps_the_new_claim(self):
        number = self.ask()
        job = self.step(FakeClaude(steps=5))
        self.addCleanup(job["output"].close)
        rounds.claim_round(self.inputs, number, "terminal", now=job["claim"]["expires_at"])

        with contextlib.redirect_stdout(io.StringIO()):
            respond.fail(job, "поздний сбой")

        self.assertEqual(rounds.open_rounds(self.inputs)[0]["claim"]["by"], "terminal")
        self.assertFalse((self.inputs / serve.RESPOND_FAILURE).exists())

    def test_startup_keeps_a_claim_from_a_live_responder(self):
        self.ask()
        job = self.step(FakeClaude(steps=5))
        self.addCleanup(job["output"].close)

        respond.release_own_claims({"pack": self.inputs})

        self.assertEqual(rounds.open_rounds(self.inputs)[0]["claim"], job["claim"])

    def test_timeouts_saved_in_respond_json_apply_to_the_next_round(self):
        rounds.write_json(self.options.file, {"timeout": 120, "implement_timeout": 900})

        current = respond.current_options(self.options)

        self.assertEqual((current.timeout, current.implement_timeout), (120, 900))

    def test_round_past_timeout_with_written_response_is_killed_but_not_failed(self):
        number = self.ask()
        claude = FakeClaude(steps=5)
        job = self.step(claude)
        rounds.write_json(respond.response_path(self.inputs, number), {"round": number, "items": []})
        job["timeout"] = 0

        with mock.patch.object(respond.os, "killpg", claude.killpg), contextlib.redirect_stdout(io.StringIO()):
            done = respond.finished(job, self.options)

        self.assertEqual((done, job["process"].returncode, job["error"]), (True, -9, None))
        self.assertFalse((self.inputs / serve.RESPOND_FAILURE).exists())

    def test_claude_that_lingers_after_its_result_with_a_written_response_is_stopped_and_not_failed(self):
        number = self.ask()
        claude = FakeClaude(steps=5, stream=[event("result", subtype="success", result="ответил", is_error=False)])
        job = self.step(claude)
        rounds.write_json(respond.response_path(self.inputs, number), {"round": number, "items": []})

        with mock.patch.object(respond.os, "killpg", claude.killpg), contextlib.redirect_stdout(io.StringIO()):
            early = respond.finished(job, self.options)
            job["ended"] -= respond.LINGER
            done = respond.finished(job, self.options)

        self.assertEqual((early, done, job["process"].returncode, job["error"]), (False, True, -9, None))
        self.assertIn("claude не завершился", (self.inputs / "respond.log").read_text())

    def test_silent_claude_with_a_written_response_is_stopped_and_one_without_a_response_is_not(self):
        number = self.ask()
        claude = FakeClaude(steps=9)
        job = self.step(claude)
        job["heard"] = respond.time.monotonic() - respond.SILENCE

        with mock.patch.object(respond.os, "killpg", claude.killpg), contextlib.redirect_stdout(io.StringIO()):
            waiting = respond.finished(job, self.options)
            rounds.write_json(respond.response_path(self.inputs, number), {"round": number, "items": []})
            done = respond.finished(job, self.options)

        self.assertEqual((waiting, done, job["error"]), (False, True, None))

    def test_round_past_timeout_is_killed_and_failed(self):
        number = self.ask()
        self.options.timeout = 0
        claude = FakeClaude(steps=5)

        with mock.patch.object(respond.os, "killpg", claude.killpg):
            job = self.once(claude)

        self.assertEqual((job["process"].returncode, claude.running), (-9, 0))
        self.assertEqual(claude.signals, [(job["process"].pid, respond.signal.SIGTERM), (job["process"].pid, respond.signal.SIGKILL)])
        self.assertTrue(claude.calls[0][1]["start_new_session"])
        self.assertIn("нет ответа за 0 с", json.loads((self.inputs / serve.RESPOND_FAILURE).read_text())["error"])
        self.assertTrue(self.saved()["session"])
        self.assertIn(number, [item["round"] for item in rounds.open_rounds(self.inputs) if item["claim"] is None])

    def test_round_from_failure_file_is_skipped(self):
        failed = self.ask()
        rounds.write_json(self.inputs / serve.RESPOND_FAILURE, {"round": failed, "at": "", "error": "x"})
        later = self.ask()
        claude = FakeClaude()

        self.assertEqual(self.once(claude)["number"], later)

        self.assertIsNone(self.once(claude))
        self.assertEqual(len(claude.calls), 1)

    def test_live_foreign_claim_is_not_taken(self):
        number = self.ask()
        rounds.claim_round(self.inputs, number, "терминальная сессия")
        claude = FakeClaude()

        self.assertIsNone(self.once(claude))

        self.assertEqual(claude.calls, [])
        self.assertEqual(rounds.read_complete_json(rounds.rounds_dir(self.inputs) / f"{number}-claim.json")["by"], "терминальная сессия")

    def test_own_claim_left_by_killed_responder_is_released_on_start(self):
        number = self.ask()
        rounds.claim_round(self.inputs, number, respond.RESPONDER)
        claude = FakeClaude()

        self.assertEqual(self.main(claude), 0)

        self.assertEqual(len(claude.calls), 1)
        self.assertIsNotNone(rounds.read_complete_json(rounds.rounds_dir(self.inputs) / f"{number}-response.json"))

    def test_allowed_tools_and_plugin_dir_are_passed_with_tools_last(self):
        self.ask()
        self.options.allowed_tools, self.options.plugin_dir = "Bash(sayso *) Edit", "/plugins/sayso"
        claude = FakeClaude()

        self.once(claude)

        command = claude.calls[0][0]
        self.assertEqual(command[-2:], ["--allowedTools", "Bash(sayso *) Edit"])
        self.assertEqual(command[command.index("--plugin-dir") + 1], "/plugins/sayso")
        self.assertEqual(command[command.index("--permission-mode") + 1], "acceptEdits")
        self.assertIn("/plugins/sayso", [command[i + 1] for i, arg in enumerate(command) if arg == "--add-dir"])

    def test_installed_plugin_dir_is_added_to_working_dirs_so_the_skill_can_read_its_references(self):
        self.ask()
        claude = FakeClaude()
        with unittest.mock.patch.object(respond, "installed_plugin_dir", return_value=("/home/me/.claude/plugins/cache/sayso/sayso/0.1.0", "/home/me/sayso/plugin")):
            self.once(claude)

        command = claude.calls[0][0]
        added = [command[i + 1] for i, arg in enumerate(command) if arg == "--add-dir"]
        self.assertEqual(added[-2:], ["/home/me/.claude/plugins/cache/sayso/sayso/0.1.0", "/home/me/sayso/plugin"])
        self.assertNotIn("--plugin-dir", command)

    def test_installed_plugin_dir_comes_from_claude_plugin_list(self):
        listing = ('[{"id": "revdiff@revdiff", "installPath": "/p/revdiff"}, {"id": "sayso@sayso", "installPath": "/p/cache/sayso", "readFromFolder": "/p/sayso/plugin"},'
                   ' {"id": "sayso@sayso", "scope": "local", "installPath": "/p/cache/sayso", "readFromFolder": "/p/sayso/plugin"}]')
        run = lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=listing, stderr="")
        broken = lambda *a, **k: (_ for _ in ()).throw(OSError("нет claude"))

        with unittest.mock.patch.object(respond, "installed_plugin_dir", self.real_plugin_dir):
            self.assertEqual(respond.installed_plugin_dir.__wrapped__(run), ("/p/cache/sayso", "/p/sayso/plugin"))
            self.assertEqual(respond.installed_plugin_dir.__wrapped__(broken), ())

    def test_packs_take_turns_one_round_each_with_one_claude_at_a_time(self):
        other = self.pack("other")
        for inputs in (self.inputs, self.inputs, other, other):
            self.ask(inputs)
        claude = FakeClaude(steps=1)
        state, served = {}, []

        for _ in range(12):
            job = self.step(claude, state, respond.registry_packs(self.registry))
            if job and (not served or served[-1] != (job["name"], job["number"])):
                served.append((job["name"], job["number"]))

        self.assertEqual(served, [("pack", 1), ("other", 1), ("pack", 2), ("other", 2)])
        self.assertEqual(claude.most, 1)
        self.assertEqual(rounds.open_rounds(self.inputs) + rounds.open_rounds(other), [])

    def test_running_round_does_not_block_step_and_stop_releases_it(self):
        self.ask()
        claude = FakeClaude(steps=100)
        state = {}

        first = self.step(claude, state)
        second = self.step(claude, state)
        with mock.patch.object(respond.os, "killpg", claude.killpg):
            respond.stop(state)

        self.assertIs(first, second)
        self.assertEqual(len(claude.calls), 1)
        self.assertEqual((claude.running, rounds.open_rounds(self.inputs)[0]["claim"]), (0, None))
        self.assertEqual([pid for pid, _ in claude.signals], [first["process"].pid] * 2)

    def test_command_asks_for_stream_json_before_variadic_flags(self):
        self.ask()
        claude = FakeClaude()

        self.once(claude)

        command = claude.calls[0][0]
        self.assertEqual(command[command.index("--output-format"):][:3], ["--output-format", "stream-json", "--verbose"])
        self.assertLess(command.index("--verbose"), command.index("--add-dir"))

    def test_running_round_writes_progress_from_whole_lines_only(self):
        number = self.ask()
        bash = event("assistant", tool("Bash", command="sayso rounds check"))
        claude = FakeClaude(steps=3, stream=[event("assistant", tool("Read", file_path="/repo/A.scala")), bash[:20], bash[20:]])
        state, seen = {}, []

        for _ in range(4):
            self.step(claude, state)
            seen.append(rounds.read_complete_json(self.inputs / respond.PROGRESS))

        self.assertEqual([item and (item["round"], item["steps"], item["last"]) for item in seen],
                         [None, (number, 1, "читает A.scala"), (number, 1, "читает A.scala"), (number, 2, "запускает sayso rounds check")])
        self.assertEqual(seen[-1]["recent"], ["читает A.scala", "запускает sayso rounds check"])

    def test_finished_stream_logs_result_text_and_drops_progress(self):
        self.ask()
        claude = FakeClaude(steps=1, stream=[event("assistant", tool("Read", file_path="/repo/A.scala")),
                                             event("result", subtype="success", result="Ответил на вопрос 1", is_error=False)])

        self.once(claude)

        log = (self.inputs / "respond.log").read_text()
        self.assertIn("код 0\nОтветил на вопрос 1", log)
        self.assertNotIn('"type"', log)
        self.assertFalse((self.inputs / respond.PROGRESS).exists())

    def test_failed_stream_reports_error_result(self):
        self.ask()
        claude = FakeClaude(answer=False, code=1, stream=[event("result", subtype="error_during_execution", result="лимит исчерпан", is_error=True)])

        self.assertEqual(self.main(claude, "--inputs", str(self.inputs)), 1)

        self.assertEqual(json.loads((self.inputs / serve.RESPOND_FAILURE).read_text())["error"], "claude завершился с кодом 1: лимит исчерпан")

    def test_events_are_printed_with_pack_name(self):
        self.ask()
        claude = FakeClaude()
        state = {}

        self.step(claude, state)
        started = self.output
        self.step(claude, state)

        self.assertEqual(started.strip(), "pack: раунд 1: отвечаю…")
        self.assertRegex(self.output, r"^pack: раунд 1: ответ готов за \d+с")

    def test_pack_switched_off_in_pack_yaml_is_skipped(self):
        (self.inputs / "pack.yaml").write_text(yaml.safe_dump({**self.saved(), "respond": False}))
        self.ask()
        claude = FakeClaude()

        self.assertIsNone(self.step(claude))

        self.assertEqual(claude.calls, [])
        self.assertIsNone(rounds.open_rounds(self.inputs)[0]["claim"])

    def test_live_lock_next_to_registry_blocks_second_responder(self):
        parent = os.getppid()
        lock = self.registry.parent / "respond.lock"
        lock.write_text(str(parent))
        self.ask()
        claude = FakeClaude()

        self.assertEqual(self.main(claude, "--inputs", str(self.inputs)), 1)

        self.assertEqual(claude.calls, [])
        self.assertIn(f"pid {parent}", self.output)
        self.assertEqual(lock.read_text(), str(parent))
        self.assertFalse((self.inputs / "respond.lock").exists())

    def test_dead_lock_is_taken_over_and_dropped_on_exit(self):
        dead = subprocess.Popen(["true"])
        dead.wait()
        lock = self.registry.parent / "respond.lock"
        lock.write_text(str(dead.pid))

        self.assertEqual(self.main(FakeClaude()), 0)

        self.assertFalse(lock.exists())

    def test_flags_are_saved_to_respond_json_and_used_next_time(self):
        self.ask()
        self.main(FakeClaude(), "--allowed-tools", "Bash(sayso *)", "--timeout", "120")
        self.ask()
        claude = FakeClaude()

        self.main(claude, "--plugin-dir", "/plugins/sayso")

        saved = json.loads((self.registry.parent / "respond.json").read_text())
        self.assertEqual(saved, {"backend": "claude", "permission_mode": "acceptEdits", "allowed_tools": "Bash(sayso *)", "plugin_dir": "/plugins/sayso", "timeout": 120,
                                 "implement_timeout": 10800})
        command = claude.calls[0][0]
        self.assertEqual(command[-2:], ["--allowedTools", "Bash(sayso *)"])
        self.assertEqual(command[command.index("--plugin-dir") + 1], "/plugins/sayso")

    def test_codex_creates_its_own_session_and_never_resumes_claude_session(self):
        self.options.backend = "codex"
        respond.save_session(self.inputs, "claude-old")
        self.ask()
        codex = FakeClaude(stream=[event("thread.started", thread_id="codex-new"),
                                  event("item.completed", item={"type": "agent_message", "text": "Ответ Codex"}), event("turn.completed")])

        self.once(codex)

        command = codex.calls[0][0]
        self.assertEqual(command[:2], ["codex", "exec"])
        self.assertNotIn("resume", command)
        self.assertNotIn("claude-old", command)
        self.assertIn('sandbox_mode="workspace-write"', command)
        self.assertFalse(any("bypass" in arg for arg in command))
        self.assertEqual((self.saved()["session"], self.saved()["codex_session"]), ("claude-old", "codex-new"))
        self.assertEqual(serve.responder_summary(self.inputs, False)["session"], "codex-ne")
        self.assertIn("Ответ Codex", (self.inputs / respond.LOG).read_text())

    def test_codex_resumes_only_its_saved_session(self):
        self.options.backend = "codex"
        respond.save_session(self.inputs, "codex-old", "codex")
        self.ask()
        codex = FakeClaude()

        self.once(codex)

        self.assertEqual(codex.calls[0][0][:4], ["codex", "exec", "resume", "codex-old"])

    def test_codex_adds_writable_pack_and_neighbour_repos_without_claude_flags(self):
        settings = self.saved()
        settings["repo_extra"] = "other=/other/repo"
        (self.inputs / "pack.yaml").write_text(yaml.safe_dump(settings))

        command = respond.codex_command(self.inputs, 1, None, self.repo)

        roots = next(arg for arg in command if arg.startswith("sandbox_workspace_write.writable_roots="))
        self.assertEqual(json.loads(roots.split("=", 1)[1]), [str(self.inputs), "/other/repo"])
        self.assertNotIn("--allowedTools", command)
        self.assertNotIn("--plugin-dir", command)

    def test_codex_failure_keeps_the_round_open_and_reports_error(self):
        self.options.backend = "codex"
        number = self.ask()
        codex = FakeClaude(code=1, answer=False, stream=[event("turn.failed", error={"message": "Нет доступа"})])

        self.once(codex)

        failure = json.loads((self.inputs / serve.RESPOND_FAILURE).read_text())
        self.assertEqual(failure["round"], number)
        self.assertIn("codex завершился с кодом 1: Нет доступа", failure["error"])
        self.assertIsNone(rounds.open_rounds(self.inputs)[0]["claim"])

    def test_codex_stream_shows_commands_and_file_changes(self):
        events = [json.loads(event("item.started", item={"type": "command_execution", "command": "sayso status"})),
                  json.loads(event("item.completed", item={"type": "file_change", "changes": [{"path": "/repo/A.scala"}]}))]

        self.assertEqual([action for item in events for action in respond.event_actions(item)], ["запускает sayso status", "правит A.scala"])

    def denied(self, *commands):
        stream = [event("result", subtype="success", result="ответил", is_error=False,
                        permission_denials=[{"tool_name": "Bash", "tool_use_id": "t", "tool_input": {"command": command}} for command in commands])]
        number = self.ask()
        self.once(FakeClaude(stream=stream))
        return number

    def test_denied_command_is_recorded_with_its_rule_and_round_still_succeeds(self):
        number = self.denied("curl -s -m 2 http://stage/api")

        entries = respond.read_denied(self.inputs)

        self.assertEqual([(entry["rule"], entry["tool"], entry["command"], entry["round"]) for entry in entries],
                         [("Bash(curl *)", "Bash", "curl -s -m 2 http://stage/api", number)])
        self.assertFalse((self.inputs / serve.RESPOND_FAILURE).exists())

    def test_compound_command_gives_rules_per_segment_without_cd_and_allowed(self):
        self.options.allowed_tools = "Bash(git *) Bash(sayso:*)"

        rules = respond.denied_rules("Bash", "cd /repo && X=1 Y=2 curl -s a | jq . ; git log || sayso status; psql -c 1", self.options.allowed_tools)

        self.assertEqual(rules, ["Bash(curl *)", "Bash(jq *)", "Bash(psql *)"])

    def test_same_rule_denied_again_is_not_duplicated(self):
        first = self.denied("curl a")
        self.denied("curl b", "jq .")

        entries = respond.read_denied(self.inputs)

        self.assertEqual([(entry["rule"], entry["round"]) for entry in entries], [("Bash(curl *)", first), ("Bash(jq *)", first + 1)])

    def test_rule_added_to_respond_json_between_rounds_reaches_next_command(self):
        self.options.allowed_tools = "Bash(sayso *)"
        rounds.write_json(self.options.file, {"allowed_tools": "Bash(sayso *) Bash(curl *)"})
        self.ask()
        claude = FakeClaude()

        self.once(claude)

        self.assertEqual(claude.calls[0][0][-2:], ["--allowedTools", "Bash(sayso *) Bash(curl *)"])

    def test_allow_adds_rule_to_respond_json_and_drops_the_denial(self):
        rounds.write_json(self.options.file, {"timeout": 120, "allowed_tools": "Bash(sayso *)"})
        self.denied("curl a | jq .")

        allowed = respond.allow_rule(self.inputs, self.registry, "Bash(curl *)")

        self.assertTrue(allowed)
        self.assertEqual(json.loads(self.options.file.read_text()), {"timeout": 120, "allowed_tools": "Bash(sayso *) Bash(curl *)"})
        self.assertEqual([entry["rule"] for entry in respond.read_denied(self.inputs)], ["Bash(jq *)"])

    def test_allow_refuses_rule_that_was_not_denied(self):
        self.denied("curl a")

        allowed = respond.allow_rule(self.inputs, self.registry, "Bash(rm *)")

        self.assertFalse(allowed)
        self.assertFalse(self.options.file.exists())
        self.assertEqual(len(respond.read_denied(self.inputs)), 1)


class ServeRespondTest(unittest.TestCase):

    def setUp(self):
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.registry = self.root / "home" / "packs.json"
        self.inputs = self.root / "pack"
        self.inputs.mkdir()
        (self.inputs / "respond.yaml").write_text(yaml.safe_dump({"repo": str(self.root)}))
        serve.register(self.registry, self.inputs)
        self.options = respond.argparse.Namespace(permission_mode="acceptEdits", allowed_tools="", plugin_dir="", timeout=60, implement_timeout=60,
                                                  file=self.registry.parent / "respond.json")
        self.real_plugin_dir = respond.installed_plugin_dir
        self.enterContext(unittest.mock.patch.object(respond, "installed_plugin_dir", return_value=()))

    def test_watch_step_runs_responder_after_rebuilds(self):
        rounds.create_round(self.inputs, [{"id": "C-1"}], "abc", kind="question")
        claude, state = FakeClaude(), {}

        with contextlib.redirect_stdout(io.StringIO()) as out:
            serve.watch_step(self.registry, {}, (self.options, state), popen=claude)
            serve.watch_step(self.registry, {}, (self.options, state), popen=claude)

        self.assertEqual(len(claude.calls), 1)
        self.assertIn("pack: раунд 1: ответ готов", out.getvalue())
        self.assertEqual(rounds.open_rounds(self.inputs), [])

    def test_watch_step_without_respond_does_not_start_claude(self):
        rounds.create_round(self.inputs, [{"id": "C-1"}], "abc", kind="question")
        claude = FakeClaude()

        serve.watch_step(self.registry, {}, popen=claude)

        self.assertEqual(claude.calls, [])

    def test_serve_respond_refuses_while_responder_lock_is_live(self):
        (self.inputs / "page.html").write_text("<html></html>")
        (self.registry.parent / "respond.lock").write_text(str(os.getppid()))

        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = serve.main(["--inputs", str(self.inputs), "--watch", "--respond", "--port", "1", "--registry", str(self.registry)])

        self.assertEqual(code, 1)
        self.assertIn("уже работает", out.getvalue())

    def test_respond_without_watch_is_refused(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = serve.main(["--inputs", str(self.inputs), "--respond", "--registry", str(self.registry)])

        self.assertEqual(code, 1)
        self.assertIn("--watch", out.getvalue())

    def test_pack_summary_shows_responder_state(self):
        (self.inputs / "respond.yaml").write_text(yaml.safe_dump({"repo": str(self.root), "session": "0123456789abcdef"}))
        rounds.write_json(self.inputs / serve.RESPOND_FAILURE, {"round": 3, "at": "", "error": "x"})

        summary = serve.pack_summary("pack", self.inputs, True)["respond"]

        self.assertEqual(summary, {"running": True, "off": False, "session": "01234567", "failed": {"round": 3, "error": "x"},
                                   "claim": None, "progress": None, "last": None, "elsewhere": None, "denied": [],
                                   "listener": None, "taken": None, "inputs": str(self.inputs)})

    def test_summary_names_other_pack_the_responder_is_busy_with(self):
        other = self.root / "other"
        (other / "rounds").mkdir(parents=True)
        rounds.create_round(other, [{"id": "task:1"}], "abc", kind="question")
        rounds.claim_round(other, 1, respond.RESPONDER)
        packs = {"mine": {"inputs": str(self.inputs)}, "KO-2": {"inputs": str(other)}}

        waiting = serve.responder_summary(self.inputs, True, packs)["elsewhere"]
        working = serve.responder_summary(other, True, packs)["elsewhere"]

        self.assertEqual(({key: waiting[key] for key in ("pack", "round", "kind")}, working), ({"pack": "KO-2", "round": 1, "kind": "question"}, None))

    def test_pack_summary_shows_progress_of_claimed_round_only(self):
        rounds.create_round(self.inputs, [{"id": "task:1"}], "abc", kind="question")
        rounds.claim_round(self.inputs, 1, respond.RESPONDER)
        progress = {"round": 1, "at": "", "steps": 3, "recent": ["читает A.scala", "пишет…"], "last": "пишет…"}
        rounds.write_json(self.inputs / respond.PROGRESS, progress)
        current = serve.pack_summary("pack", self.inputs, True)["respond"]["progress"]
        rounds.write_json(self.inputs / respond.PROGRESS, {**progress, "round": 7})

        stale = serve.pack_summary("pack", self.inputs, True)["respond"]["progress"]

        self.assertEqual((current, stale), ({"steps": 3, "last": "пишет…", "recent": ["читает A.scala", "пишет…"]}, None))

    def pack_state(self):
        return self.call("GET", "/p/pack/api/state")[1]["respond"]

    def call(self, method, path, body=None):
        server = ThreadingHTTPServer(("127.0.0.1", 0), None)
        port = server.server_address[1]
        server.RequestHandlerClass = serve.make_handler(self.registry, port)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            connection = HTTPConnection("127.0.0.1", port)
            connection.request(method, path, body=None if body is None else json.dumps(body), headers={"X-Review-Pack": "1"})
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()
            server.shutdown()
            server.server_close()

    def test_pack_state_shows_responder_running_while_lock_pid_is_alive(self):
        respond.lock_path(self.registry).write_text(str(os.getpid()))

        self.assertTrue(self.pack_state()["running"])

    def test_pack_state_shows_no_responder_when_lock_pid_is_dead(self):
        finished = subprocess.Popen(["true"])
        finished.wait()
        respond.lock_path(self.registry).write_text(str(finished.pid))

        self.assertFalse(self.pack_state()["running"])

    def test_pack_state_shows_round_claimed_by_responder(self):
        rounds.create_round(self.inputs, [{"id": "C-1"}], "abc")
        rounds.create_round(self.inputs, [{"id": "task:1"}], "abc", kind="question")
        rounds.claim_round(self.inputs, 1, "pid 42", now=1700000000)
        rounds.claim_round(self.inputs, 2, respond.RESPONDER)

        claim = self.pack_state()["claim"]

        taken = rounds.open_rounds(self.inputs)[1]["claim"]
        self.assertEqual(claim, {"round": 2, "kind": "question", "since": taken["claimed_at"]})

    def test_pack_state_lists_denied_commands(self):
        respond.record_denials(self.inputs, 3, {"permission_denials": [{"tool_name": "Bash", "tool_input": {"command": "curl -s a"}}]}, "")

        self.assertEqual(self.pack_state()["denied"], [{"rule": "Bash(curl *)", "command": "curl -s a", "round": 3}])

    def test_allow_from_page_answers_with_summary_without_the_denial(self):
        respond.record_denials(self.inputs, 3, {"permission_denials": [{"tool_name": "WebFetch", "tool_input": {"url": "x"}}]}, "")

        with contextlib.redirect_stdout(io.StringIO()):
            refused = self.call("POST", "/p/pack/api/respond/allow", {"rule": "Bash(rm *)"})
            status, summary = self.call("POST", "/p/pack/api/respond/allow", {"rule": "WebFetch"})

        self.assertEqual((refused[0], status, summary["denied"]), (400, 200, []))
        self.assertEqual(json.loads(respond.options_path(self.registry).read_text())["allowed_tools"], "WebFetch")

    def test_pack_state_shows_responder_turned_off_by_pack(self):
        (self.inputs / "respond.yaml").write_text(yaml.safe_dump({"repo": str(self.root), "respond": False}))

        self.assertTrue(self.pack_state()["off"])

    def test_pack_state_shows_last_log_line_without_time_and_cut(self):
        respond.write_log(self.inputs, 1, "продолжаю сессию 0123")
        respond.write_log(self.inputs, 2, "x" * 200)

        last = self.pack_state()["last"]

        self.assertEqual((last[:14], len(last), last[-1]), ("раунд 2: xxxxx", 120, "…"))


if __name__ == "__main__":
    unittest.main()
