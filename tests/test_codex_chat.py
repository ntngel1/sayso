import contextlib
import io
import json
import shutil
import subprocess
import sys
from unittest import mock

import yaml

from sayso import approvals, chat, rounds
from sayso.hooks import codex
import test_chat


class CodexChatTests(test_chat.ChatFixture):

    mutations = test_chat.ChatEvidenceTests.mutations
    proven_pack = test_chat.ChatEvidenceTests.proven_pack

    def native_event(self, found, *replies):
        questions = [question for question in chat.client_questions(found["questions"], "codex") if question["id"] in dict(replies)]
        answers = {item_id: {"answers": [value]} for item_id, value in replies}
        return {"cwd": str(self.root), "session_id": "codex-test", "tool_name": "request_user_input", "hook_event_name": "PostToolUse",
                "tool_input": {"questions": questions}, "tool_response": [{"type": "input_text", "text": json.dumps({"answers": answers})}]}

    def run_hook(self, event, code=0):
        with mock.patch("sys.stdin", io.StringIO(json.dumps(event))), contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(codex.main("chat"), code)
        return json.loads(output.getvalue()) if output.getvalue() else {}

    def async_event(self, found):
        return {"cwd": str(self.root), "session_id": "codex-test", "tool_use_id": "call-test", "tool_name": "request_user_input_async",
                "hook_event_name": "PostToolUse", "tool_input": {"questions": chat.client_questions(found["questions"], "codex-async")},
                "tool_response": [{"type": "input_text", "text": '{"accepted":true}'}]}

    def reply(self, event, index, answer):
        question = event["tool_input"]["questions"][index]
        return {"cwd": event["cwd"], "session_id": event["session_id"], "hook_event_name": "UserPromptSubmit",
                "prompt": json.dumps([{"questionItemId": json.dumps(["request_user_input_async", event["tool_use_id"], index]),
                                       "question": question["title"], "answer": answer}])}

    def test_native_result_signs_scenario_and_approve_writes_signature(self):
        self.build_task()

        output = self.run_hook(self.native_event(chat.plan(self.pack), ("S-1-1", "Верно")))
        with contextlib.redirect_stdout(io.StringIO()):
            approvals.main(["--pack", str(self.pack), "--draft", str(self.spec), "--by", "kirill"])

        self.assertIn("записаны оценки", output["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(self.verdicts()["S-1-1"]["v"], "ok")
        self.assertTrue(self.verdicts()["S-1-1"]["hash"])
        self.assertIn("S-1-1", (self.spec / "approvals.yaml").read_text())

    def test_alternative_and_custom_answers_are_not_consent(self):
        self.build_task()

        self.run_hook(self.native_event(chat.plan(self.pack), ("D-1-1", "b: 503"), ("S-1-1", "нужно иначе")))

        self.assertEqual(self.verdicts()["D-1-1"]["choice"], "opt1")
        self.assertEqual(self.verdicts()["D-1-1"]["v"], "bad")
        self.assertEqual(self.verdicts()["S-1-1"]["v"], "bad")

    def test_changed_native_options_do_not_sign(self):
        self.build_task()
        event = self.native_event(chat.plan(self.pack), ("S-1-1", "Верно"))
        event["tool_input"]["questions"][0]["options"][0] = {"label": "Верно", "description": "другой смысл"}

        self.run_hook(event)

        self.assertEqual(self.verdicts(), {})

    def test_native_skip_or_multiple_selection_does_not_sign(self):
        self.build_task()
        for selected in ([], ["Верно", "Ошибка"]):
            with self.subTest(selected=selected):
                event = self.native_event(chat.plan(self.pack), ("S-1-1", "Верно"))
                event["tool_response"] = {"answers": {"S-1-1": {"answers": selected}}}
                self.run_hook(event)
                self.assertEqual(self.verdicts(), {})

    def test_cancelled_native_question_does_not_sign(self):
        self.build_task()
        event = self.native_event(chat.plan(self.pack), ("S-1-1", "Верно"))
        event["tool_response"] = [{"type": "input_text", "text": "Question cancelled"}]

        self.assertIn("подпись нужна на странице", self.run_hook(event)["systemMessage"])

        self.assertEqual(self.verdicts(), {})

    def test_duplicate_native_questions_fail_closed(self):
        self.build_task()
        event = self.native_event(chat.plan(self.pack), ("S-1-1", "Верно"))
        event["tool_input"]["questions"] *= 2

        self.assertIn("подпись нужна на странице", self.run_hook(event)["systemMessage"])

        self.assertEqual(self.verdicts(), {})

    def test_native_replay_does_not_replace_signature(self):
        self.build_task()
        event = self.native_event(chat.plan(self.pack), ("S-1-1", "Верно"))
        self.run_hook(event)
        previous = (self.pack / "verdicts.json").read_bytes()

        self.run_hook(event)

        self.assertEqual((self.pack / "verdicts.json").read_bytes(), previous)

    def test_native_evidence_answer_signs_only_proven_tests(self):
        found = self.proven_pack()

        self.run_hook(self.native_event(found, (chat.TESTS_ID, chat.EVIDENCE_YES["label"])))

        self.assertEqual(self.verdicts()["pin:S-1-1"]["choice"], "evidence")
        self.assertNotIn("pin:S-1-2", self.verdicts())

    def test_pin_receipt_requires_current_bodies_and_the_same_evidence_verdict(self):
        found = self.proven_pack()
        self.run_hook(self.native_event(found, (chat.TESTS_ID, chat.EVIDENCE_YES["label"])))
        with contextlib.redirect_stdout(io.StringIO()):
            approvals.main(["--pack", str(self.pack), "--draft", str(self.spec), "--by", "kirill"])
        self.assertTrue(chat.receipt_state(self.pack, "pin:S-1-1")[1])
        path = self.spec / "pins.yaml"
        saved = yaml.safe_load(path.read_text())
        for change in ({"stale": True}, {"verdict": "rejected"}, {"chosen_via": "manual"}, {"body_hash": "changed"}):
            with self.subTest(change=change):
                path.write_text(yaml.safe_dump([{**saved[0], **change}, *saved[1:]]))
                self.assertFalse(chat.receipt_state(self.pack, "pin:S-1-1")[1])

    def test_sibling_clone_finds_registered_page_for_real_codex_reply(self):
        self.build_task()
        self.git("remote", "add", "origin", str(self.root))
        sibling = self.root / "sibling"
        self.git("clone", "--quiet", str(self.root), str(sibling))
        rounds.write_json(self.root / "home/packs.json", {"ko-1-2": {"inputs": str(self.pack), "port": 8877}})
        event = self.async_event(chat.plan(self.pack))
        prompt = self.reply(event, 0, "Верно")
        parsed = json.loads(prompt["prompt"])
        parsed[0]["question"] = " ".join(parsed[0]["question"].split())[:80]
        wrapped = "<send_user_message_question_reply>\n" + json.dumps(parsed) + "\n</send_user_message_question_reply>"
        output = self.run_hook({**prompt, "cwd": str(sibling), "prompt": wrapped})
        item_id = chat.asked_id(parsed[0]["question"])
        self.assertIn(f"http://127.0.0.1:8877/p/ko-1-2/?item={item_id}", output["systemMessage"])
        self.assertEqual(self.verdicts(), {})

    def test_async_acceptance_alone_does_not_sign(self):
        self.build_task()

        self.run_hook(self.async_event(chat.plan(self.pack)))

        self.assertEqual(self.verdicts(), {})

    def test_async_text_reply_is_visible_and_cannot_sign_even_the_exact_question(self):
        self.build_task()
        event = self.async_event(chat.plan(self.pack))
        self.run_hook(event)
        index = next(i for i, question in enumerate(event["tool_input"]["questions"]) if question["title"].startswith("S-1-1:"))
        reply = self.reply(event, index, "Верно")
        answers = json.loads(reply["prompt"])
        answers[0]["question"] = " ".join(answers[0]["question"].split())[:280]
        wrapped = "<send_user_message_question_reply>\n" + json.dumps(answers) + "\n</send_user_message_question_reply>"
        for body in (reply["prompt"], wrapped):
            output = self.run_hook({**reply, "prompt": body})
            self.assertIn("S-1-1: Ответ учтён, подпись нужна на странице.", output["systemMessage"])
            self.assertEqual(self.verdicts(), {})
        self.assertNotIn("Ответ учтён", chat.receipt_state(self.pack, "S-1-1")[0])

    def test_native_replay_of_same_choice_after_version_change_gets_new_hash(self):
        self.build_task()
        old = self.native_event(chat.plan(self.pack), ("S-1-1", "Верно"))
        self.run_hook(old)
        self.assertTrue(self.verdicts()["S-1-1"]["hash"])
        scenarios = approvals.load_draft(self.spec)["scenario"]
        scenario = next(item for item in scenarios if item["id"] == "S-1-1")
        scenario["when"] += " повторно"
        (self.spec / "scenarios.yaml").write_text(yaml.safe_dump(scenarios, allow_unicode=True))
        current = approvals.item_hash("scenario", scenario)
        self.build_task()
        self.run_hook(old)
        self.assertNotEqual(self.verdicts()["S-1-1"]["hash"], current)
        self.run_hook(self.native_event(chat.plan(self.pack), ("S-1-1", "Верно")))
        self.assertEqual(self.verdicts()["S-1-1"]["hash"], current)

    def test_live_spec_edit_before_package_rebuild_prevents_native_signature(self):
        self.build_task()
        event = self.native_event(chat.plan(self.pack), ("S-1-1", "Верно"))
        scenarios = approvals.load_draft(self.spec)["scenario"]
        next(item for item in scenarios if item["id"] == "S-1-1")["when"] += " повторно"
        (self.spec / "scenarios.yaml").write_text(yaml.safe_dump(scenarios, allow_unicode=True))
        self.assertIn("спецификация изменилась", self.run_hook(event)["systemMessage"])
        self.assertEqual(self.verdicts(), {})

    def test_identical_questions_in_two_packages_only_sign_the_named_version(self):
        self.build_task()
        twin = self.pack.with_name("second")
        shutil.copytree(self.pack, twin)
        event = self.native_event(chat.plan(twin), ("S-1-1", "Верно"))
        text = self.run_hook(event)["systemMessage"]
        self.assertEqual(self.verdicts(), {})
        self.assertTrue(json.loads((twin / "verdicts.json").read_text())["S-1-1"]["chat"])
        self.assertNotIn("подпись нужна на странице", text)

    def test_swapped_question_id_is_not_a_signature(self):
        self.build_task()
        event = self.native_event(chat.plan(self.pack), ("S-1-1", "Верно"))
        event["tool_input"]["questions"][0]["id"] = "S-1-2"
        self.assertIn("подпись нужна на странице", self.run_hook(event)["systemMessage"])
        self.assertEqual(self.verdicts(), {})

    def test_receipt_distinguishes_recorded_verdict_and_applied_signature_after_rebuild(self):
        self.build_task()
        self.run_hook(self.native_event(chat.plan(self.pack), ("S-1-1", "Верно")))
        self.assertFalse(chat.receipt_state(self.pack, "S-1-1")[1])
        with contextlib.redirect_stdout(io.StringIO()):
            approvals.main(["--pack", str(self.pack), "--draft", str(self.spec), "--by", "kirill"])
        self.build_task()
        self.assertTrue(chat.receipt_state(self.pack, "S-1-1")[1])
        self.sign([self.signature("S-1-1", verdict="approved", accept_risk=True)])
        self.assertFalse(chat.receipt_state(self.pack, "S-1-1")[1])

    def test_async_other_session_cannot_answer_pending_question(self):
        self.build_task()
        event = self.async_event(chat.plan(self.pack))
        self.run_hook(event)
        reply = {**self.reply(event, 0, "Верно"), "session_id": "other"}

        self.run_hook(reply)

        self.assertEqual(self.verdicts(), {})

    def test_async_changed_options_are_not_remembered(self):
        self.build_task()
        event = self.async_event(chat.plan(self.pack))
        event["tool_input"]["questions"][0]["options"] = ["Верно"]
        self.run_hook(event)

        self.run_hook(self.reply(event, 0, "Верно"))

        self.assertEqual(self.verdicts(), {})

    def test_async_changed_question_text_in_reply_does_not_sign(self):
        self.build_task()
        event = self.async_event(chat.plan(self.pack))
        self.run_hook(event)
        reply = self.reply(event, 0, "Верно")
        answers = json.loads(reply["prompt"])
        answers[0]["question"] += " другое"
        reply["prompt"] = json.dumps(answers)

        self.run_hook(reply)

        self.assertEqual(self.verdicts(), {})

    def test_async_stale_question_does_not_sign(self):
        self.build_task()
        event = self.async_event(chat.plan(self.pack))
        self.run_hook(event)
        index = next(i for i, question in enumerate(event["tool_input"]["questions"]) if question["title"].startswith("S-1-1:"))
        items = json.loads((self.pack / "claims.json").read_text())["items"]
        self.write_items("claims.json", [{**item, "title": "Новое поведение"} if item["id"] == "S-1-1" else item for item in items])

        self.run_hook(self.reply(event, index, "Верно"))

        self.assertEqual(self.verdicts(), {})

    def test_async_plain_text_is_not_consent(self):
        self.build_task()
        event = self.async_event(chat.plan(self.pack))
        self.run_hook(event)

        self.run_hook({"cwd": str(self.root), "session_id": "codex-test", "hook_event_name": "UserPromptSubmit", "prompt": "да, всё верно"})

        self.assertEqual(self.verdicts(), {})

    def test_async_unrelated_question_cannot_sign(self):
        self.build_task()
        event = self.async_event(chat.plan(self.pack))
        event["tool_input"]["questions"][0]["title"] += " изменено"
        self.run_hook(event)

        self.run_hook(self.reply(event, 0, "Верно"))

        self.assertEqual(self.verdicts(), {})

    def test_cli_native_chat_hook_writes_real_verdict(self):
        self.build_task()
        event = self.native_event(chat.plan(self.pack), ("S-1-1", "Верно"))

        result = subprocess.run([sys.executable, "-m", "sayso.cli", "hook", "chat", "--codex"],
                                input=json.dumps(event), capture_output=True, text=True)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.verdicts()["S-1-1"]["v"], "ok")

    def test_cli_questions_preserve_complete_option_text_for_async_client(self):
        self.build_task()

        _, found = self.questions("--client", "codex-async")

        question = next(question for question in found["questions"] if question["title"].startswith("D-1-1:"))
        self.assertIn("реализовано. 409 — как параллельный", question["title"])
        self.assertEqual(question["options"], ["a: 409 (рекомендация)", "b: 503"])
