import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from sayso import codex_setup, rounds, task_pack
from sayso.hooks import check_draft, guard_approvals


class CodexHookTests(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def event(self, patch):
        return {"tool_name": "apply_patch", "tool_input": {"command": patch}, "cwd": str(self.root)}

    def guard(self, patch):
        with mock.patch("sys.stdin", io.StringIO(json.dumps(self.event(patch)))), contextlib.redirect_stdout(io.StringIO()) as output:
            guard_approvals.main()
        return json.loads(output.getvalue()) if output.getvalue() else None

    def test_guard_checks_all_files_of_a_patch(self):
        result = self.guard("*** Begin Patch\n*** Add File: ok.txt\n+ok\n*** Add File: approvals.yaml\n+[]\n*** End Patch")

        self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_guard_protects_deleted_and_renamed_owner_files(self):
        for operation in ("*** Delete File: pins.yaml", "*** Update File: verdicts.json\n*** Move to: other.json\n@@\n-{}\n+{}",
                          "*** Update File: other.json\n*** Move to: waivers.yaml\n@@\n-{}\n+{}"):
            with self.subTest(operation=operation):
                result = self.guard(f"*** Begin Patch\n{operation}\n*** End Patch")

                self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_guard_resolves_symlinks_to_owner_files(self):
        (self.root / "alias.yaml").symlink_to(self.root / "approvals.yaml")

        result = self.guard("*** Begin Patch\n*** Add File: alias.yaml\n+[]\n*** End Patch")

        self.assertIn("approvals.yaml", result["hookSpecificOutput"]["permissionDecisionReason"])

    def test_guard_rejects_unknown_patch_formats(self):
        result = self.guard("неизвестный патч")

        self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_guard_rejects_amendment_without_owner_request(self):
        result = self.guard("*** Begin Patch\n*** Add File: change.yaml\n+removes_non_goals: [1]\n*** End Patch")

        self.assertIn("без решения владельца", result["hookSpecificOutput"]["permissionDecisionReason"])

    def test_guard_allows_ordinary_multi_file_patch(self):
        result = self.guard("*** Begin Patch\n*** Update File: A.scala\n@@\n-old\n+new\n*** Add File: scenarios.yaml\n+[]\n*** End Patch")

        self.assertIsNone(result)

    def test_post_hook_checks_each_edited_draft_and_uses_codex_exit_code(self):
        for name in ("one", "two"):
            (self.root / name).mkdir()
            (self.root / name / "change.yaml").write_text("task: KO-1\n")
        patch = "*** Begin Patch\n*** Add File: one/scenarios.yaml\n+[]\n*** Add File: two/scenarios.yaml\n+[]\n*** End Patch"
        with (mock.patch("sys.stdin", io.StringIO(json.dumps(self.event(patch)))),
              mock.patch.object(check_draft, "draft_errors", return_value=[{"where": "scenarios.yaml", "message": "Ошибка"}]) as validate,
              contextlib.redirect_stderr(io.StringIO()) as error):
            code = check_draft.main(codex=True)

        self.assertEqual(code, 2)
        self.assertEqual(validate.call_count, 2)
        self.assertIn("Ошибка", error.getvalue())

    def test_cli_dispatches_patch_without_starting_a_model(self):
        patch = "*** Begin Patch\n*** Add File: verdicts.json\n+{}\n*** End Patch"

        result = subprocess.run([sys.executable, "-m", "sayso.cli", "hook", "guard", "--codex"],
                                input=json.dumps(self.event(patch)), capture_output=True, text=True)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_codex_session_survives_rebuild_and_is_used_by_listener(self):
        path = self.root / "pack.yaml"
        path.write_text("session: claude-old\ncodex_session: codex-new\nrespond: false\n")
        with mock.patch.dict("os.environ", {"CODEX_THREAD_ID": "codex-new", "CLAUDE_CODE_SESSION_ID": "claude-old"}):
            rounds.listen(self.root, "KO-1", "now")

        self.assertEqual(task_pack.kept_responder(path), {"session": "claude-old", "codex_session": "codex-new", "respond": False})
        self.assertEqual(rounds.read_complete_json(self.root / rounds.LISTENING)["session"], "codex-new")


class CodexInstallTests(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo, self.home = self.root / "repo", self.root / "home"
        (self.repo / ".git").mkdir(parents=True)
        (self.repo / ".codex").mkdir()
        self.hooks = self.repo / ".codex/hooks.json"
        self.existing = {"hooks": {"PreToolUse": [{"matcher": "^(apply_patch|Bash)$", "hooks": [{"type": "command", "command": "project-guard"}]}]}}
        self.hooks.write_text(json.dumps(self.existing))

    def test_install_preserves_project_hooks_and_repeated_install_is_idempotent(self):
        codex_setup.install(self.repo, self.home)
        first = self.hooks.read_bytes()

        codex_setup.install(self.repo, self.home)

        hooks = json.loads(first)["hooks"]
        self.assertEqual(hooks["PreToolUse"][0]["hooks"][0]["command"], "project-guard")
        self.assertEqual(len(hooks["PreToolUse"][0]["hooks"]), 2)
        self.assertEqual(first, self.hooks.read_bytes())
        self.assertEqual(json.loads(self.hooks.with_name("hooks.json.before-sayso").read_text()), self.existing)
        self.assertTrue((self.home / ".agents/skills/review-pack/references/implementer.md").is_file())
        self.assertEqual(len(list((self.home / ".codex/agents").glob("*.toml"))), 5)

    def test_install_keeps_responder_options_and_selects_codex_without_starting_it(self):
        options = self.home / ".review-pack/respond.json"
        options.parent.mkdir(parents=True)
        options.write_text('{"timeout": 900, "allowed_tools": "Bash(git *)"}')

        codex_setup.install(self.repo, self.home)

        self.assertEqual(json.loads(options.read_text()), {"timeout": 900, "allowed_tools": "Bash(git *)", "backend": "codex"})

    def test_update_moves_owned_hooks_to_new_matcher_without_duplicates(self):
        old = {"hooks": {"PreToolUse": [{"matcher": "^apply_patch$", "hooks": [
            {"type": "command", "command": "project-guard"}, {"type": "command", "command": "sayso hook guard --codex"}]}]}}
        self.hooks.write_text(json.dumps(old))

        codex_setup.install(self.repo, self.home)

        groups = json.loads(self.hooks.read_text())["hooks"]["PreToolUse"]
        self.assertEqual(groups[0]["hooks"], [{"type": "command", "command": "project-guard"}])
        owned = [group for group in groups if any(hook["command"] == "sayso hook guard --codex" for hook in group["hooks"])]
        self.assertEqual([group["matcher"] for group in owned], ["^(apply_patch|Bash)$"])

    def test_install_registers_native_question_and_prompt_events(self):
        codex_setup.install(self.repo, self.home)

        hooks = json.loads(self.hooks.read_text())["hooks"]

        self.assertIn("UserPromptSubmit", hooks)
        self.assertNotIn("userPromptSubmit", hooks)
        matcher = next(group["matcher"] for group in hooks["PostToolUse"] if any(h["command"] == "sayso hook chat --codex" for h in group["hooks"]))
        for name in ("request_user_input", "request_user_input_async", "functions.request_user_input", "functions.request_user_input_async"):
            self.assertRegex(name, matcher)
        self.assertNotRegex("unrelated.request_user_input", matcher)
        self.assertEqual(hooks["Stop"][0]["hooks"][0]["command"], "sayso hook stop --codex")

    def test_install_refuses_to_overwrite_an_unrelated_existing_skill(self):
        skill = self.home / ".agents/skills/review-pack/SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("Чужой скилл")

        with self.assertRaisesRegex(ValueError, "Существующий файл отличается"):
            codex_setup.install(self.repo, self.home)

        self.assertEqual(json.loads(self.hooks.read_text()), self.existing)
        self.assertEqual(skill.read_text(), "Чужой скилл")

    def test_install_refuses_to_overwrite_user_edits_to_an_installed_agent(self):
        codex_setup.install(self.repo, self.home)
        agent = self.home / ".codex/agents/analyst.toml"
        agent.write_text("Мои правки")

        with self.assertRaisesRegex(ValueError, "Существующий файл отличается"):
            codex_setup.install(self.repo, self.home)

        self.assertEqual(agent.read_text(), "Мои правки")
