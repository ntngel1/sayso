import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from sayso import approvals, chat, opencode_setup
from sayso.hooks import check_draft, opencode
import test_chat


class OpenCodeTests(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / ".git").mkdir()

    def hook(self, tool, data, action="guard"):
        event = {"tool": tool, "input": data, "cwd": str(self.root), "sessionID": "ses_test"}
        with mock.patch("sys.stdin", io.StringIO(json.dumps(event))), contextlib.redirect_stdout(io.StringIO()) as output:
            code = opencode.main(action)
        self.assertEqual(code, 0)
        return json.loads(output.getvalue())

    def test_patch_checks_every_file(self):
        patch = "*** Begin Patch\n*** Add File: good.txt\n+ok\n*** Delete File: approvals.yaml\n*** End Patch"
        self.assertIn("approvals.yaml", self.hook("patch", {"patchText": patch})["reason"])

    def test_write_and_edit_protect_owner_files(self):
        for tool in ("write", "edit", "multiedit"):
            for name in ("approvals.yaml", "pins.yaml", "waivers.yaml", "verdicts.json"):
                with self.subTest(tool=tool, name=name):
                    self.assertIn(name, self.hook(tool, {"filePath": name, "content": "{}"})["reason"])

    def test_native_write_and_edit_protect_owner_files(self):
        for tool in ("write", "edit"):
            with self.subTest(tool=tool):
                self.assertIn("approvals.yaml", self.hook(tool, {"path": "approvals.yaml", "content": "[]"})["reason"])

    def test_patch_protects_rename_source(self):
        patch = "*** Begin Patch\n*** Update File: pins.yaml\n*** Move to: ordinary.yaml\n@@\n-old\n+new\n*** End Patch"
        self.assertIn("pins.yaml", self.hook("patch", {"patchText": patch})["reason"])

    def test_guard_resolves_symlinks(self):
        (self.root / "alias").symlink_to(self.root / "verdicts.json")
        self.assertIn("verdicts.json", self.hook("write", {"filePath": "alias", "content": "{}"})["reason"])

    def test_guard_rejects_unknown_patch(self):
        self.assertIn("границы", self.hook("apply_patch", {"patch": "unknown"})["reason"])

    def test_guard_rejects_ownerless_amendments_in_multiedit(self):
        result = self.hook("multiedit", {"filePath": "change.yaml", "edits": [{"oldString": "", "newString": "removes_non_goals: [1]"}]})
        self.assertIn("без решения владельца", result["reason"])

    def test_guard_allows_ordinary_edit(self):
        self.assertEqual(self.hook("edit", {"filePath": "code.py", "oldString": "old", "newString": "new"}), {})

    def test_malformed_write_fails_closed(self):
        with mock.patch("sys.stdin", io.StringIO('{"tool":"write","input":{}}')), contextlib.redirect_stdout(io.StringIO()) as output:
            code = opencode.main("guard")
        self.assertEqual(code, 1)
        self.assertIn("нет пути", json.loads(output.getvalue())["reason"])

    def test_draft_checks_each_changed_spec(self):
        for folder in ("one", "two"):
            (self.root / folder).mkdir()
            (self.root / folder / "change.yaml").write_text("task: T-1\n")
        patch = "*** Begin Patch\n*** Add File: one/scenarios.yaml\n+[]\n*** Add File: two/scenarios.yaml\n+[]\n*** End Patch"
        with mock.patch.object(check_draft, "draft_errors", return_value=[{"where": "spec", "message": "Ошибка"}]) as validate:
            result = self.hook("patch", {"patchText": patch}, "draft")
        self.assertEqual(validate.call_count, 2)
        self.assertIn("Ошибка", result["reason"])

    def test_draft_validator_failure_is_returned_as_context(self):
        (self.root / "change.yaml").write_text("task: T-1\n")
        with mock.patch.object(check_draft.subprocess, "run", side_effect=FileNotFoundError("sayso")):
            result = self.hook("write", {"filePath": "scenarios.yaml", "content": "[]"}, "draft")

        self.assertNotIn("reason", result)
        self.assertIn("Не удалось проверить черновик", result["context"])

    def test_install_is_idempotent_and_preserves_settings(self):
        config = self.root / "opencode.jsonc"
        config.write_text('// настройки владельца\n{"plugins": ["other"]}')
        opencode_setup.install(self.root)
        first = {str(path): path.read_bytes() for path in (self.root / ".opencode").rglob("*") if path.is_file()}
        opencode_setup.install(self.root)
        self.assertEqual(first, {str(path): path.read_bytes() for path in (self.root / ".opencode").rglob("*") if path.is_file()})
        self.assertEqual(config.read_text(), '// настройки владельца\n{"plugins": ["other"]}')
        self.assertTrue((self.root / ".opencode/skills/review-pack/references/judge.md").is_file())
        self.assertEqual(json.loads((self.root / ".opencode/plugins/sayso/command.json").read_text()), [sys.executable, "-m", "sayso.cli"])

    def test_install_does_not_overwrite_user_changes(self):
        opencode_setup.install(self.root)
        path = self.root / ".opencode/plugins/sayso/index.js"
        path.write_text("Мои изменения")
        with self.assertRaisesRegex(ValueError, "Существующий файл отличается"):
            opencode_setup.install(self.root)
        self.assertEqual(path.read_text(), "Мои изменения")

    def test_install_rejects_unrelated_skill_before_writing_plugin(self):
        path = self.root / ".opencode/skills/review-pack/SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_text("Чужой скилл")
        with self.assertRaises(ValueError):
            opencode_setup.install(self.root)
        self.assertFalse((self.root / ".opencode/plugins").exists())

    def test_install_rejects_symlink_directory(self):
        destination = self.root / "elsewhere"
        destination.mkdir()
        (self.root / ".opencode").symlink_to(destination, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "symlink"):
            opencode_setup.install(self.root)
        self.assertEqual(list(destination.iterdir()), [])

    def test_cli_guards_patch_without_starting_model(self):
        event = {"tool": "patch", "input": {"patchText": "*** Begin Patch\n*** Delete File: waivers.yaml\n*** End Patch"}, "cwd": str(self.root)}
        result = subprocess.run([sys.executable, "-m", "sayso.cli", "hook", "guard", "--opencode"],
                                input=json.dumps(event), capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("waivers.yaml", json.loads(result.stdout)["reason"])

    @unittest.skipUnless(shutil.which("node"), "Нужен Node.js для теста плагина")
    def test_plugin_hooks_and_subprocess_bridge(self):
        result = subprocess.run(["node", "--test", str(Path(__file__).with_name("opencode_plugin.mjs"))],
                                env={**os.environ, "SAYSO_TEST_PYTHON": sys.executable}, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class OpenCodeChatTests(test_chat.ChatFixture):

    mutations = test_chat.ChatEvidenceTests.mutations
    proven_pack = test_chat.ChatEvidenceTests.proven_pack

    def native_event(self, found, *replies):
        questions = [{"question": item["question"], "header": item["header"], "options": [dict(option) for option in item["options"]], "multiple": False}
                     for item in found["questions"] if item["id"] in dict(replies)]
        answers = [[dict(replies)[chat.asked_id(item["question"])]] for item in questions]
        return {"cwd": str(self.root), "sessionID": "ses_test", "tool": "question", "input": {"questions": questions},
                "result": {"output": {"answers": answers}, "metadata": {"answers": answers}, "content": "Не разбирать этот текст"}}

    def answer_native(self, event, code=0):
        with mock.patch("sys.stdin", io.StringIO(json.dumps(event))), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(opencode.main("chat"), code)
        return json.loads(out.getvalue())

    def test_native_answers_become_signed_scenario_and_decision(self):
        self.build_task()
        event = self.native_event(chat.plan(self.pack), ("D-1-1", "b: 503"), ("S-1-1", "Верно"))

        result = self.answer_native(event)
        with contextlib.redirect_stdout(io.StringIO()):
            approvals.main(["--pack", str(self.pack), "--draft", str(self.spec), "--by", "kirill"])

        self.assertEqual(self.verdicts()["D-1-1"]["choice"], "opt1")
        self.assertEqual(self.verdicts()["S-1-1"]["v"], "ok")
        self.assertTrue(self.verdicts()["S-1-1"]["hash"])
        self.assertIn("записаны оценки из чата (2)", result["context"])
        self.assertIn("S-1-1", (self.spec / "approvals.yaml").read_text())

    def test_native_custom_answer_is_not_approval(self):
        self.build_task()

        self.answer_native(self.native_event(chat.plan(self.pack), ("S-1-1", "другое поведение"), ("D-1-1", "третий вариант")))

        self.assertEqual(self.verdicts()["S-1-1"]["v"], "bad")
        self.assertEqual(self.verdicts()["D-1-1"]["choice"], "own")

    def test_native_changed_options_are_rejected(self):
        self.build_task()
        event = self.native_event(chat.plan(self.pack), ("S-1-1", "Верно"))
        event["input"]["questions"][0]["options"][0]["description"] += " изменено"

        result = self.answer_native(event)

        self.assertEqual(self.verdicts(), {})
        self.assertIn("не совпадают", result["context"])

    def test_native_question_stale_after_rebuild_is_rejected(self):
        self.build_task()
        event = self.native_event(chat.plan(self.pack), ("S-1-1", "Верно"))
        items = json.loads((self.pack / "claims.json").read_text())["items"]
        self.write_items("claims.json", [{**item, "title": "Новое поведение"} if item["id"] == "S-1-1" else item for item in items])

        self.answer_native(event)

        self.assertEqual(self.verdicts(), {})

    def test_native_multiple_and_empty_answers_are_not_written(self):
        self.build_task()
        for selected, multiple in (([], False), (["Верно", "Ошибка"], False), (["Верно"], True)):
            with self.subTest(selected=selected, multiple=multiple):
                event = self.native_event(chat.plan(self.pack), ("S-1-1", "Верно"))
                event["input"]["questions"][0]["multiple"] = multiple
                event["result"]["output"]["answers"][0] = selected
                self.answer_native(event)
                self.assertEqual(self.verdicts(), {})

    def test_native_answer_count_mismatch_fails_closed(self):
        self.build_task()
        event = self.native_event(chat.plan(self.pack), ("S-1-1", "Верно"), ("S-1-2", "Верно"))
        event["result"]["output"]["answers"].pop()

        self.answer_native(event, code=1)

        self.assertEqual(self.verdicts(), {})

    def test_native_unstructured_response_does_not_sign(self):
        self.build_task()
        event = self.native_event(chat.plan(self.pack), ("S-1-1", "Верно"))
        event["result"] = {"content": 'User has answered your questions: "S-1-1"="Верно"'}

        self.answer_native(event, code=1)

        self.assertEqual(self.verdicts(), {})

    def test_native_metadata_answers_are_supported(self):
        self.build_task()
        event = self.native_event(chat.plan(self.pack), ("S-1-1", "Верно"))
        del event["result"]["output"]

        self.answer_native(event)

        self.assertEqual(self.verdicts()["S-1-1"]["v"], "ok")

    def test_native_conflicting_output_and_metadata_do_not_sign(self):
        self.build_task()
        event = self.native_event(chat.plan(self.pack), ("S-1-1", "Верно"))
        event["result"]["metadata"] = {"answers": [["Ошибка"]]}

        self.answer_native(event, code=1)

        self.assertEqual(self.verdicts(), {})

    def test_native_duplicate_questions_do_not_sign(self):
        self.build_task()
        event = self.native_event(chat.plan(self.pack), ("S-1-1", "Верно"))
        event["input"]["questions"] *= 2
        event["result"]["output"]["answers"] *= 2

        self.answer_native(event, code=1)

        self.assertEqual(self.verdicts(), {})

    def test_native_replayed_answer_does_not_replace_verdict(self):
        self.build_task()
        event = self.native_event(chat.plan(self.pack), ("S-1-1", "Верно"))
        self.answer_native(event)
        first = (self.pack / "verdicts.json").read_bytes()

        result = self.answer_native(event)

        self.assertEqual(first, (self.pack / "verdicts.json").read_bytes())
        self.assertIn("уже оценён", result["context"])

    def test_native_evidence_question_signs_only_proven_tests(self):
        found = self.proven_pack()

        self.answer_native(self.native_event(found, (chat.TESTS_ID, chat.EVIDENCE_YES["label"])))

        self.assertEqual(self.verdicts()["pin:S-1-1"]["choice"], "evidence")
        self.assertNotIn("pin:S-1-2", self.verdicts())

    def test_native_custom_answer_to_evidence_question_signs_nothing(self):
        found = self.proven_pack()

        self.answer_native(self.native_event(found, (chat.TESTS_ID, "покажи тесты")))

        self.assertEqual(self.verdicts(), {})

    def test_cli_chat_hook_writes_real_verdicts_without_model(self):
        self.build_task()
        event = self.native_event(chat.plan(self.pack), ("S-1-1", "Верно"))

        result = subprocess.run([sys.executable, "-m", "sayso.cli", "hook", "chat", "--opencode"],
                                input=json.dumps(event), capture_output=True, text=True)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("записаны оценки", json.loads(result.stdout)["context"])
        self.assertEqual(self.verdicts()["S-1-1"]["v"], "ok")

    @unittest.skipUnless(shutil.which("node"), "Нужен Node.js для теста установленного плагина")
    def test_installed_bridge_writes_real_chat_verdicts(self):
        self.build_task()
        opencode_setup.install(self.root)
        event = self.native_event(chat.plan(self.pack), ("S-1-1", "Верно"))
        bridge = (self.root / ".opencode/plugins/sayso/bridge.js").as_uri()
        command = json.loads((self.root / ".opencode/plugins/sayso/command.json").read_text())
        script = (f'import {{ hook }} from {json.dumps(bridge)}; import {{ readFileSync }} from "node:fs"; '
                  f'console.log(await hook({json.dumps(command)}, "chat", JSON.parse(readFileSync(0, "utf8"))));')

        result = subprocess.run(["node", "--input-type=module", "-e", script], input=json.dumps(event), capture_output=True, text=True)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("записаны оценки", result.stdout)
        self.assertEqual(self.verdicts()["S-1-1"]["v"], "ok")
