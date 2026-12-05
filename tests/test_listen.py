import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

import yaml

from sayso import respond, rounds, serve


def dead_pid():
    finished = subprocess.Popen(["true"])
    finished.wait()
    return finished.pid


class ListenTest(unittest.TestCase):

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.inputs = self.root / "pack"
        self.inputs.mkdir()
        (self.inputs / "respond.yaml").write_text(yaml.safe_dump({"repo": str(self.root)}))
        self.registry = self.root / "home" / "packs.json"
        serve.register(self.registry, self.inputs)
        self.enterContext(mock.patch.object(rounds, "LISTEN_BEAT", 0.02))

    def wait_in_thread(self, wait=10):
        result = {}

        def run():
            with contextlib.redirect_stdout(io.StringIO()) as out:
                result["code"] = rounds.main(["pending", "--inputs", str(self.inputs), "--by", "KO-1", "--wait", str(wait)])
            result["out"] = out.getvalue()

        thread = threading.Thread(target=run)
        thread.start()
        self.addCleanup(thread.join)
        return thread, result

    def until(self, condition, seconds=5):
        deadline = time.monotonic() + seconds
        while not condition() and time.monotonic() < deadline:
            time.sleep(0.01)
        return condition()

    def write_listening(self, pid, age):
        rounds.write_json(self.inputs / rounds.LISTENING, {"by": "KO-1", "pid": pid, "session": "", "since": "2026-12-01T10:00:00+00:00",
                                                           "at": "2026-12-01T10:00:00+00:00", "ts": time.time() - age})

    def test_waiting_session_leaves_listening_mark_and_removes_it_when_a_question_arrives(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "s-1", "CODEX_THREAD_ID": ""}):
            thread, result = self.wait_in_thread()
            listening = self.until(lambda: rounds.listener(self.inputs))
        rounds.create_round(self.inputs, [{"id": "C-1"}], "abc", kind="question")
        thread.join(5)

        self.assertEqual((listening["by"], listening["session"]), ("KO-1", "s-1"))
        self.assertEqual(result["code"], 0)
        self.assertEqual(result["out"].splitlines()[0], f"Раунд 1 · вопрос с карточки: {self.inputs / 'rounds' / '1-request.json'}")
        self.assertFalse((self.inputs / rounds.LISTENING).exists())
        self.assertEqual(rounds.load_rounds(self.inputs)[0]["claim"]["by"], "KO-1")

    def test_waiting_session_wakes_on_implement_round_and_points_to_its_section(self):
        thread, result = self.wait_in_thread()
        self.until(lambda: rounds.listener(self.inputs))
        rounds.create_round(self.inputs, [], "abc", kind=rounds.IMPLEMENT)
        thread.join(5)

        first, second = result["out"].splitlines()[:2]
        self.assertTrue(first.startswith("Раунд 1 · работа по подписанному: "))
        self.assertIn("раздел «Работа по подписанному»", second)
        self.assertIn(f"sayso rounds check --inputs {self.inputs} --round 1", second)

    def test_wait_that_times_out_removes_listening_mark(self):
        thread, result = self.wait_in_thread(wait=1)
        listened = self.until(lambda: rounds.listener(self.inputs))
        thread.join(5)

        self.assertTrue(listened)
        self.assertEqual(result["code"], 1)
        self.assertFalse((self.inputs / rounds.LISTENING).exists())

    def test_pending_without_wait_leaves_no_listening_mark(self):
        with contextlib.redirect_stdout(io.StringIO()):
            code = rounds.main(["pending", "--inputs", str(self.inputs), "--by", "KO-1"])

        self.assertEqual((code, (self.inputs / rounds.LISTENING).exists()), (1, False))

    def test_stale_or_dead_listening_mark_means_nobody_listens(self):
        self.write_listening(os.getpid(), age=rounds.LISTEN_FRESH + 5)
        stale = rounds.listener(self.inputs)
        self.write_listening(dead_pid(), age=0)
        dead = rounds.listener(self.inputs)
        self.write_listening(os.getpid(), age=0)

        self.assertEqual((stale, dead), (None, None))
        self.assertEqual(rounds.listener(self.inputs)["by"], "KO-1")

    def test_responder_skips_pack_with_live_listener_and_takes_it_once_listener_is_dead(self):
        rounds.create_round(self.inputs, [{"id": "C-1"}], "abc", kind="question")
        options = respond.argparse.Namespace(**respond.DEFAULTS)
        self.write_listening(os.getpid(), age=0)
        skipped = respond.next_round(self.inputs, options)
        self.write_listening(dead_pid(), age=0)

        self.assertIsNone(skipped)
        self.assertEqual(respond.next_round(self.inputs, options)["round"], 1)

    def test_state_shows_listener_and_round_taken_by_session(self):
        rounds.create_round(self.inputs, [{"id": "C-1"}], "abc")
        rounds.create_round(self.inputs, [{"id": "task:1"}], "abc", kind="question")
        self.write_listening(os.getpid(), age=0)
        rounds.claim_round(self.inputs, 1, "KO-1")
        rounds.claim_round(self.inputs, 2, respond.RESPONDER)

        summary = serve.responder_summary(self.inputs, False)

        self.assertEqual(summary["listener"]["by"], "KO-1")
        self.assertEqual({key: summary["taken"][key] for key in ("round", "kind", "by")}, {"round": 1, "kind": "batch", "by": "KO-1"})
        self.assertEqual((summary["claim"]["round"], summary["inputs"]), (2, str(self.inputs)))

    def test_state_without_listener_and_with_expired_session_claim_shows_neither(self):
        rounds.create_round(self.inputs, [{"id": "C-1"}], "abc")
        rounds.claim_round(self.inputs, 1, "KO-1", now=time.time() - rounds.CLAIM_TTL_SECONDS - 1)

        summary = serve.responder_summary(self.inputs, False)

        self.assertEqual((summary["listener"], summary["taken"]), (None, None))

    def test_serve_without_respond_still_runs_the_watcher_that_chains_implement(self):
        started = []
        args = serve.argparse.Namespace(host="127.0.0.1", port=0, allow_host=[], respond=False, watch=False,
                                        registry=str(self.registry), inputs=str(self.inputs))
        with mock.patch.object(serve.threading, "Thread", side_effect=lambda **kw: started.append(kw) or mock.Mock()), \
                mock.patch.object(serve, "ThreadingHTTPServer", return_value=mock.Mock(server_port=8123, serve_forever=mock.Mock(side_effect=KeyboardInterrupt))), \
                contextlib.redirect_stdout(io.StringIO()):
            serve.run_server(args)

        self.assertEqual([(kw["target"], kw["args"]) for kw in started], [(serve.watch, (str(self.registry), None, False))])
        self.assertEqual(serve.load_registry(self.registry)[self.inputs.name]["port"], 8123)


if __name__ == "__main__":
    unittest.main()
