import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import unittest
from unittest import mock

import yaml

from sayso import approvals, chat, rounds
from test_task import TaskFixture

HOOK = Path(__file__).parent.parent / "src" / "sayso" / "hooks" / "chat_verdicts.py"
SPEC = importlib.util.spec_from_file_location("chat_verdicts", HOOK)
chat_verdicts = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(chat_verdicts)


def asked(found, item_id, reply, **change):
    question = {**next(item for item in found["questions"] if item["id"] == item_id), **change}
    return question, {question["question"]: reply}


def event(cwd, *pairs):
    return {"cwd": str(cwd), "tool_name": "AskUserQuestion", "tool_input": {"questions": [question for question, _ in pairs]},
            "tool_response": {"questions": [question for question, _ in pairs], "answers": {key: value for _, reply in pairs for key, value in reply.items()},
                              "annotations": {}}}


class ChatFixture(TaskFixture):

    def setUp(self):
        super().setUp()
        self.pack = self.root / "local" / "review-pack" / "ko-1"
        home = self.root / "home"
        patcher = mock.patch.dict(os.environ, {"REVIEW_PACK_HOME": str(home)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def questions(self, *flags):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = chat.main(["questions", "--pack", str(self.pack), "--json", *flags])
        return code, json.loads(out.getvalue())

    def answer(self, *pairs):
        with mock.patch("sys.stdin", io.StringIO(json.dumps(event(self.root, *pairs)))), contextlib.redirect_stdout(io.StringIO()) as out:
            code = chat.main(["answer"])
        self.assertEqual(code, 0)
        return out.getvalue()

    def verdicts(self):
        return rounds.read_complete_json(self.pack / "verdicts.json") or {}

    def write_items(self, name, items):
        data = json.loads((self.pack / name).read_text())
        rounds.write_json(self.pack / name, {**data, "items": items})


class ChatQuestionTests(ChatFixture):

    def test_open_items_become_questions_starting_with_id_and_recommendation_goes_first(self):
        self.build_task()

        code, found = self.questions()

        self.assertEqual((code, found["allowed"]), (0, True))
        self.assertEqual(sorted(item["id"] for item in found["questions"]), ["D-1-1", "D-1-2", "S-1-1", "S-1-2"])
        fork = next(item for item in found["questions"] if item["id"] == "D-1-1")
        self.assertEqual(fork["question"], "D-1-1: Ответ при недоступном Redis\nчто отвечать.")
        self.assertEqual(fork["options"], [{"label": "a: 409 (рекомендация)", "description": "реализовано. 409 — как параллельный"},
                                           {"label": "b: 503", "description": "503 — текст ошибки"}])
        scenario = next(item for item in found["questions"] if item["id"] == "S-1-1")
        self.assertEqual([option["label"] for option in scenario["options"]], ["Верно", "Ошибка"])

    def test_more_open_items_than_the_limit_forbid_chat(self):
        self.build_task()
        claims = json.loads((self.pack / "claims.json").read_text())["items"]
        extra = [{**claims[0], "id": f"S-1-{number}", "order": 100 + number} for number in range(10, 10 + chat.CHAT_LIMIT)]
        self.write_items("claims.json", [*claims, *extra])

        code, found = self.questions()

        self.assertEqual((code, found["allowed"], found["questions"]), (1, False, []))
        self.assertEqual(found["reason"], f"пунктов {4 + chat.CHAT_LIMIT}, порог {chat.CHAT_LIMIT} — подпись на странице")

    def test_queued_verify_item_forbids_chat_and_is_named(self):
        self.build_task()
        claims = json.loads((self.pack / "claims.json").read_text())["items"]
        verify = {"id": "verify:S-1-1", "queue": True, "section": "verify", "claim": "x", "verify": {"kind": "scenario", "label": "сверка · сценарий"}}
        self.write_items("claims.json", [*claims, verify])

        code, found = self.questions()

        self.assertEqual(code, 1)
        self.assertIn("verify:S-1-1 (сверка · сценарий)", found["reason"])

    def test_rated_item_is_not_asked_again(self):
        items = self.build_task()
        rounds.write_json(self.pack / "verdicts.json", approvals.stamp({}, {"S-1-1": {"v": "ok", "choice": "ok"}}, items, self.head))

        self.assertNotIn("S-1-1", [item["id"] for item in self.questions()[1]["questions"]])


class ChatAnswerTests(ChatFixture):

    def test_answers_write_fork_scenario_and_own_choice_in_page_format(self):
        self.build_task()
        found = chat.plan(self.pack)

        output = self.answer(asked(found, "D-1-1", "b: 503"), asked(found, "S-1-1", "Верно"),
                             asked(found, "S-1-2", "ответ 404, а не 403"), asked(found, "D-1-2", "сделать третье"))

        verdicts = self.verdicts()
        bare = lambda item_id: {key: value for key, value in verdicts[item_id].items() if key not in ("hash", "head", "at")}
        self.assertEqual(bare("D-1-1"), {"note": "", "clarify": False, "v": "bad", "choice": "opt1", "choiceText": "503", "chat": True})
        self.assertEqual(bare("S-1-1"), {"note": "", "clarify": False, "v": "ok", "choice": "ok", "choiceText": "Верно", "chat": True})
        self.assertEqual(bare("S-1-2"), {"note": "ответ 404, а не 403", "clarify": False, "v": "bad", "choice": "bad", "choiceText": "Ошибка", "chat": True})
        self.assertEqual(bare("D-1-2")["choice"], "own")
        self.assertEqual(verdicts["S-1-1"]["hash"], found["items"]["S-1-1"]["hash"])
        self.assertIn("записаны оценки из чата (4): D-1-1 → 503; S-1-1 → Верно", output)
        self.assertIn(f"`sayso approve --pack {self.pack.resolve()} --draft {self.spec.resolve()} --by <владелец>`", output)

    def test_question_with_changed_text_or_options_is_not_written_and_is_named(self):
        self.build_task()
        found = chat.plan(self.pack)
        fork = asked(found, "D-1-1", "a: 409 (рекомендация)")
        changed = {**fork[0], "question": fork[0]["question"] + " Срочно."}
        options = asked(found, "S-1-1", "Верно", options=[{"label": "Верно", "description": "да"}, {"label": "Ошибка", "description": "нет"}])

        output = self.answer((changed, {changed["question"]: "a: 409 (рекомендация)"}), options)

        self.assertEqual(self.verdicts(), {})
        self.assertIn("Не записано (2): D-1-1 — текст вопроса или варианты не совпадают с пакетом", output)

    def test_foreign_question_is_ignored_silently(self):
        self.build_task()
        question = {"question": "Какой порт взять?", "header": "Порт", "options": [{"label": "80", "description": ""}, {"label": "443", "description": ""}],
                    "multiSelect": False}

        self.assertEqual(self.answer((question, {question["question"]: "443"})), "")
        self.assertFalse((self.pack / "verdicts.json").exists())

    def test_approve_moves_chat_answers_into_approvals(self):
        self.build_task()
        found = chat.plan(self.pack)
        self.answer(*[asked(found, item_id, reply) for item_id, reply in
                      (("D-1-1", "a: 409 (рекомендация)"), ("D-1-2", "b: иначе"), ("S-1-1", "Верно"), ("S-1-2", "Верно"))])

        with contextlib.redirect_stdout(io.StringIO()):
            approvals.main(["--pack", str(self.pack), "--draft", str(self.spec), "--by", "kirill"])

        signed = {entry["id"]: entry for entry in yaml.safe_load((self.spec / "approvals.yaml").read_text())}
        self.assertEqual((signed["D-1-1"]["chosen"], signed["D-1-1"]["chosen_via"], signed["D-1-2"]["chosen"]), ("a", "recommendation", "b"))
        self.assertEqual((signed["S-1-1"]["verdict"], signed["S-1-2"]["verdict"]), ("approved", "approved"))


class ChatEvidenceTests(ChatFixture):

    def mutations(self):
        results = self.root / "results" / "run-1"
        rounds.write_json(results / "mutations.json", {"head": "x", "items": [
            {"id": "m1", "file": "ok_admin/app/Refund.scala", "old": "Ok", "new": "Forbidden", "status": "killed"},
            {"id": "m2", "file": "ok_admin/app/Other.scala", "old": "a", "new": "b", "status": "killed"}]})
        return str(results.parent)

    def proven_pack(self):
        self.sign([*self.closed_forks(), self.signature("S-1-1", verdict="approved"), self.signature("S-1-2", verdict="approved")])
        self.build_task("--mutations", self.mutations())
        return chat.plan(self.pack)

    def test_proven_tests_are_one_group_question_and_consent_signs_them_by_evidence(self):
        found = self.proven_pack()
        self.assertEqual([item["id"] for item in found["questions"]], [chat.TESTS_ID])
        self.assertEqual(found["questions"][0]["question"], "tests: Тесты (1) доказаны мутациями или судьёй: S-1-1 — подписать по доказательствам?")

        self.answer(asked(found, chat.TESTS_ID, chat.EVIDENCE_YES["label"]))
        with contextlib.redirect_stdout(io.StringIO()):
            approvals.main(["--pack", str(self.pack), "--draft", str(self.spec), "--by", "kirill"])

        verdict = self.verdicts()["pin:S-1-1"]
        self.assertEqual((verdict["choice"], verdict["choiceText"], verdict["chat"]), ("evidence", "по доказательствам", True))
        pinned = yaml.safe_load((self.spec / "pins.yaml").read_text())
        self.assertEqual({(entry["scenario"], entry["verdict"], entry["chosen_via"]) for entry in pinned}, {("S-1-1", "approved", "evidence")})

    def test_own_text_on_group_question_signs_nothing_and_returns_the_text(self):
        found = self.proven_pack()

        output = self.answer(asked(found, chat.TESTS_ID, "сначала покажи тест"))

        self.assertFalse((self.pack / "verdicts.json").exists())
        self.assertIn("tests: владелец ответил своим текстом, ничего не подписано: «сначала покажи тест»", output)


class ChatHookTests(unittest.TestCase):

    def run_hook(self, stdout, sayso="/usr/local/bin/sayso"):
        result = subprocess.CompletedProcess([], 0, stdout=stdout, stderr="")
        with (mock.patch.object(chat_verdicts.shutil, "which", return_value=sayso), mock.patch.object(chat_verdicts.subprocess, "run", return_value=result) as run,
              mock.patch("sys.stdin", io.StringIO("{}")), contextlib.redirect_stdout(io.StringIO()) as out):
            code = chat_verdicts.main()
        return code, out.getvalue(), run

    def test_hook_returns_what_was_written_as_additional_context(self):
        code, output, run = self.run_hook("Пакет p: записаны оценки из чата (1): S-1-1 → Верно\n")

        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output), {"hookSpecificOutput": {"hookEventName": "PostToolUse",
                                                                     "additionalContext": "Пакет p: записаны оценки из чата (1): S-1-1 → Верно"}})
        self.assertEqual(run.call_args.args[0], ["sayso", "chat", "answer"])

    def test_hook_without_sayso_or_without_result_stays_silent(self):
        self.assertEqual(self.run_hook("", sayso=None)[:2], (0, ""))
        self.assertEqual(self.run_hook("")[:2], (0, ""))

class DshChatTests(ChatFixture):

    def dsh_event(self, found, *pairs):
        questions = [{"id": item["id"], "question": item["question"], "header": item["header"],
                      "options": item["options"], "multi_select": item["multiSelect"]} for item in found["questions"]]
        answers = [{"id": item_id, "selected": [reply]} for item_id, reply in pairs]
        return {"cwd": str(self.root), "tool_name": "ask_user_question", "tool_input": {"questions": questions},
                "tool_response": json.dumps({"answers": answers})}

    def answer_dsh(self, event):
        with mock.patch("sys.stdin", io.StringIO(json.dumps(event))), contextlib.redirect_stdout(io.StringIO()) as out:
            code = chat.main(["answer", "--pack", str(self.pack)])
        self.assertEqual(code, 0)
        return out.getvalue()

    def test_answers_by_id_are_written_like_claude_answers(self):
        self.build_task()
        found = chat.plan(self.pack)

        output = self.answer_dsh(chat_verdicts.claude_event(self.dsh_event(found, ("D-1-1", "b: 503"), ("S-1-1", "Верно"))))

        verdicts = self.verdicts()
        self.assertEqual((verdicts["D-1-1"]["choice"], verdicts["S-1-1"]["v"]), ("opt1", "ok"))
        self.assertIn("записаны оценки из чата (2)", output)

    def test_custom_text_is_an_own_choice(self):
        self.build_task()
        found = chat.plan(self.pack)
        event = self.dsh_event(found)
        event["tool_response"] = json.dumps({"answers": [{"id": "D-1-2", "selected": [], "custom": "сделать третье"}]})

        self.answer_dsh(chat_verdicts.claude_event(event))

        self.assertEqual(self.verdicts()["D-1-2"]["choice"], "own")

    def test_several_selected_or_skipped_answers_are_not_written(self):
        self.build_task()
        found = chat.plan(self.pack)
        event = self.dsh_event(found)
        event["tool_response"] = json.dumps({"answers": [{"id": "S-1-1", "selected": ["Верно", "Ошибка"]},
                                                          {"id": "S-1-2", "selected": []}]})

        output = self.answer_dsh(chat_verdicts.claude_event(event))

        self.assertEqual(self.verdicts(), {})
        self.assertIn("S-1-1 — нет ответа или выбрано несколько вариантов", output)
        self.assertIn("S-1-2 — нет ответа или выбрано несколько вариантов", output)

    def test_hook_transforms_the_payload_before_sayso_chat(self):
        question = {"id": "S-1-1", "question": "S-1-1: Текст\nутверждение", "header": "S-1-1",
                    "options": [{"label": "Верно", "description": "да"}], "multi_select": False}
        event = {"cwd": "/tmp", "tool_name": "ask_user_question", "tool_input": {"questions": [question]},
                 "tool_response": json.dumps({"answers": [{"id": "S-1-1", "selected": ["Верно"]}]})}
        result = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        with (mock.patch.object(chat_verdicts.shutil, "which", return_value="/usr/local/bin/sayso"),
              mock.patch.object(chat_verdicts.subprocess, "run", return_value=result) as run,
              mock.patch("sys.stdin", io.StringIO(json.dumps(event)))):
            self.assertEqual(chat_verdicts.main(dsh=True), 0)

        sent = json.loads(run.call_args.kwargs["input"])
        self.assertEqual(sent["tool_response"], {"answers": {"S-1-1: Текст\nутверждение": "Верно"}})
        self.assertEqual(sent["tool_input"]["questions"], [{"question": "S-1-1: Текст\nутверждение", "header": "S-1-1",
                                                            "options": [{"label": "Верно", "description": "да"}], "multiSelect": False}])


if __name__ == "__main__":
    unittest.main()
