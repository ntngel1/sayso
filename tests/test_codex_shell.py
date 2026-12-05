import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from sayso.hooks import check_draft, codex, shell_guard


class CodexShellTests(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        subprocess.run(["git", "init", "-q", self.root], check=True)

    def event(self, command, **fields):
        return {"cwd": str(self.root), "session_id": "codex-test", "tool_name": "Bash", "tool_input": {"command": command}, **fields}

    def run_guard(self, command, **fields):
        with mock.patch("sys.stdin", io.StringIO(json.dumps(self.event(command, **fields)))), contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(codex.main("guard"), 0)
        return json.loads(output.getvalue()) if output.getvalue() else {}

    def test_shell_redirect_is_denied_before_file_is_created(self):
        command = "echo forged > approvals.yaml"

        result = self.run_guard(command)

        self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertFalse((self.root / "approvals.yaml").exists())

    def test_shell_writers_and_inline_scripts_are_denied(self):
        commands = ["printf fake >> pins.yaml", "tee verdicts.json", "sed -i '' 's/a/b/' approvals.yaml",
                    "python3 -c 'open(\"waivers.yaml\", \"w\").write(\"[]\")'", "rm approvals.yaml", "cp other.json verdicts.json",
                    "mv pins.yaml old.yaml", "cat <<'EOF' > approvals.yaml\nfake\nEOF", "echo x > appro\"\"vals.yaml"]
        for command in commands:
            with self.subTest(command=command):
                self.assertEqual(self.run_guard(command)["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_shell_pipes_and_chained_commands_do_not_hide_writes(self):
        for command in ("echo fake | tee approvals.yaml", "git status && rm pins.yaml", "cat ordinary.json; echo x > verdicts.json"):
            with self.subTest(command=command):
                self.assertEqual(self.run_guard(command)["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_shell_symlink_target_is_protected(self):
        (self.root / "alias").symlink_to(self.root / "verdicts.json")

        result = self.run_guard("echo x > alias")

        self.assertIn("verdicts.json", result["hookSpecificOutput"]["permissionDecisionReason"])

    def test_shell_workdir_and_cd_resolve_symlinks(self):
        folder = self.root / "nested"
        folder.mkdir()
        (folder / "alias").symlink_to(self.root / "approvals.yaml")
        for command, fields in (("echo x > alias", {"tool_cwd": str(folder)}), ("echo x > alias", {"tool_cwd": folder.as_uri()}),
                                ("cd nested && echo x > alias", {})):
            with self.subTest(command=command):
                self.assertIn("approvals.yaml", self.run_guard(command, **fields)["hookSpecificOutput"]["permissionDecisionReason"])

    def test_shell_glob_protects_owner_files(self):
        (self.root / "approvals.yaml").write_text("[]")

        result = self.run_guard("rm *.yaml")

        self.assertIn("approvals.yaml", result["hookSpecificOutput"]["permissionDecisionReason"])

    def test_shell_directory_deletion_preserves_nested_signatures(self):
        folder = self.root / "spec"
        folder.mkdir()
        (folder / "pins.yaml").write_text("[]")

        result = self.run_guard("rm -rf spec")

        self.assertIn("pins.yaml", result["hookSpecificOutput"]["permissionDecisionReason"])

    def test_shell_git_worktree_reset_cannot_overwrite_signatures(self):
        folder = self.root / "spec"
        folder.mkdir()
        (folder / "approvals.yaml").write_text("[]")

        result = self.run_guard("git reset --hard HEAD")

        self.assertIn("approvals.yaml", result["hookSpecificOutput"]["permissionDecisionReason"])

    def test_shell_git_reset_from_subdirectory_checks_repository_root(self):
        (self.root / "approvals.yaml").write_text("[]")
        nested = self.root / "nested"
        nested.mkdir()

        result = self.run_guard("git reset --hard HEAD", tool_cwd=str(nested))

        self.assertIn("approvals.yaml", result["hookSpecificOutput"]["permissionDecisionReason"])

    def test_failed_shell_cd_does_not_hide_symlink_in_original_directory(self):
        (self.root / "alias").symlink_to(self.root / "approvals.yaml")

        result = self.run_guard("cd missing || echo x > alias")

        self.assertIn("approvals.yaml", result["hookSpecificOutput"]["permissionDecisionReason"])

    def test_shell_staging_signatures_is_allowed(self):
        (self.root / "approvals.yaml").write_text("[]")

        self.assertEqual(self.run_guard("git add approvals.yaml"), {})

    def test_shell_reads_and_ordinary_writes_are_allowed(self):
        for command in ("cat approvals.yaml", "rg approved spec", "sed -n '1,20p' pins.yaml", "git diff -- approvals.yaml",
                        "echo hello > ordinary.txt", "uv run python -m unittest discover tests"):
            with self.subTest(command=command):
                self.assertEqual(self.run_guard(command), {})

    def test_shell_rg_accepts_parentheses_in_a_literal_pattern(self):
        command = r"rg -n 'write_json\(|def .*verdict|verdicts.json' src/sayso/chat.py"

        self.assertEqual(self.run_guard(command), {})

    def test_shell_rg_still_checks_output_redirection(self):
        command = r"rg -n 'write_json\(|verdicts.json' src/sayso/chat.py > verdicts.json"

        self.assertIn("verdicts.json", self.run_guard(command)["hookSpecificOutput"]["permissionDecisionReason"])

    def test_shell_reader_still_checks_command_substitution(self):
        command = '''rg -n "$(printf '%s' verdicts.json)" src/sayso/chat.py'''

        self.assertIn("verdicts.json", self.run_guard(command)["hookSpecificOutput"]["permissionDecisionReason"])

    def test_shell_git_diff_with_explicit_directory_can_read_signatures(self):
        folder = self.root / "nested"
        folder.mkdir()

        self.assertEqual(self.run_guard("git -C nested -C .. diff -- verdicts.json ordinary.txt"), {})

    def test_shell_git_reset_with_explicit_directory_checks_repository_root(self):
        folder = self.root / "nested"
        folder.mkdir()
        (self.root / "approvals.yaml").write_text("[]")

        result = self.run_guard("git -C nested reset --hard HEAD")

        self.assertIn("approvals.yaml", result["hookSpecificOutput"]["permissionDecisionReason"])

    def test_shell_git_restore_can_update_one_indexed_file_next_to_signatures(self):
        spec = self.root / "spec"
        spec.mkdir()
        (spec / "files.yaml").write_text("files: []\n")
        (spec / "approvals.yaml").write_text("[]\n")
        subprocess.run(["git", "add", "--", "spec"], cwd=self.root, check=True)
        (spec / "files.yaml").write_text("files: [changed]\n")

        self.assertEqual(self.run_guard("git restore spec/files.yaml"), {})
        self.assertEqual(self.run_guard("git -C spec restore -- files.yaml"), {})
        subprocess.run(["git", "restore", "--", "spec/files.yaml"], cwd=self.root, check=True)
        self.assertEqual((spec / "files.yaml").read_text(), "files: []\n")
        self.assertEqual((spec / "approvals.yaml").read_text(), "[]\n")

    def test_shell_git_restore_refuses_explicit_or_wide_selection_of_signatures(self):
        spec = self.root / "spec"
        spec.mkdir()
        (spec / "approvals.yaml").write_text("[]\n")
        subprocess.run(["git", "add", "--", "spec"], cwd=self.root, check=True)
        (spec / "approvals.yaml").unlink()

        for command in ("git restore -- spec/approvals.yaml", "git restore spec"):
            with self.subTest(command=command):
                reason = self.run_guard(command)["hookSpecificOutput"]["permissionDecisionReason"]
                self.assertIn("`git restore`", reason)
                self.assertIn("approvals.yaml", reason)

    def test_shell_git_restore_with_checkout_hook_keeps_repository_scope(self):
        (self.root / "files.yaml").write_text("files: []\n")
        (self.root / "approvals.yaml").write_text("[]\n")
        subprocess.run(["git", "add", "--", "files.yaml"], cwd=self.root, check=True)
        hooks = self.root / "hooks"
        hooks.mkdir()
        subprocess.run(["git", "config", "core.hooksPath", str(hooks)], cwd=self.root, check=True)
        checkout = hooks / "post-checkout"
        checkout.write_text("#!/bin/sh\nexit 0\n")
        checkout.chmod(0o755)

        result = self.run_guard("git restore files.yaml")

        self.assertIn("approvals.yaml", result["hookSpecificOutput"]["permissionDecisionReason"])

    def test_shell_git_restore_with_configured_filter_keeps_repository_scope(self):
        (self.root / "files.yaml").write_text("files: []\n")
        (self.root / "approvals.yaml").write_text("[]\n")
        (self.root / ".gitattributes").write_text("files.yaml filter=formatter\n")
        subprocess.run(["git", "add", "--", "files.yaml", ".gitattributes"], cwd=self.root, check=True)

        result = self.run_guard("git restore files.yaml")

        self.assertIn("approvals.yaml", result["hookSpecificOutput"]["permissionDecisionReason"])

    def test_shell_denial_names_switch_after_allowed_restore(self):
        (self.root / "files.yaml").write_text("files: []\n")
        (self.root / "approvals.yaml").write_text("[]\n")
        subprocess.run(["git", "add", "--", "files.yaml"], cwd=self.root, check=True)

        command = "git restore files.yaml && git switch --detach 855dda33a && sayso task-pack --help"
        reason = self.run_guard(command)["hookSpecificOutput"]["permissionDecisionReason"]

        self.assertIn("`git switch`", reason)
        self.assertIn("approvals.yaml", reason)

    def test_shell_approve_remains_allowed(self):
        self.assertEqual(self.run_guard("sayso approve --pack local/pack --draft spec/change --by owner --out approvals.yaml"), {})

    def test_shell_cannot_forge_chat_hook_events(self):
        for command in ("sayso chat answer --pack local/pack", "sayso hook chat --codex"):
            with self.subTest(command=command):
                self.assertEqual(self.run_guard(command)["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_shell_malformed_input_is_denied(self):
        self.assertEqual(self.run_guard("echo 'unclosed")["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_shell_heredoc_preserves_quotes_in_python_data(self):
        body = r'''test = 'sbt --client \'{module}/testOnly -- -z "test name"\''''
        command = f"python3 - <<'PY'\n{body}\nPY\nprintf '%s' done"

        self.assertEqual(self.run_guard(command), {})

    def test_shell_heredoc_can_filter_log_lines_by_protected_filename(self):
        command = """python3 - <<'PY'
import json
with open('session.jsonl', encoding='utf-8') as lines:
    for index, line in enumerate(lines, 1):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        output = event.get('payload', {}).get('output', '')
        if 'verdicts.json' in output:
            print(index, output)
PY"""

        self.assertEqual(self.run_guard(command), {})

    def test_shell_heredoc_does_not_assume_rebound_path_reads_the_file(self):
        command = """python3 - <<'PY'
from pathlib import Path
Path = str
print(Path('verdicts.json').read_text())
PY"""

        self.assertIn("verdicts.json", self.run_guard(command)["hookSpecificOutput"]["permissionDecisionReason"])

    def test_shell_heredoc_does_not_assume_membership_of_custom_object_is_read_only(self):
        command = """python3 - <<'PY'
class Log:
    def __contains__(self, name):
        return False
if 'verdicts.json' in Log():
    print('found')
PY"""

        self.assertIn("verdicts.json", self.run_guard(command)["hookSpecificOutput"]["permissionDecisionReason"])

    def test_shell_heredoc_can_read_protected_json_with_pathlib(self):
        command = """python3 - <<'PY'
import json
from pathlib import Path
print('Оценки', json.loads(Path('local/pack/verdicts.json').read_text()))
PY
tail -3 session.log"""

        self.assertEqual(self.run_guard(command), {})

    def test_shell_heredoc_read_keeps_other_uses_of_the_same_filename_protected(self):
        command = """python3 - <<'PY'
from pathlib import Path
print(Path('verdicts.json').read_text())
Path('verdicts.json').write_text('{}')
PY"""

        self.assertIn("verdicts.json", self.run_guard(command)["hookSpecificOutput"]["permissionDecisionReason"])

    def test_shell_jq_can_read_protected_json(self):
        command = """jq '{"pin:S-1": .["pin:S-1"]}' local/pack/verdicts.json"""

        self.assertEqual(self.run_guard(command), {})

    def test_shell_sed_can_print_multiple_address_ranges(self):
        command = """sed -n '/"pin:S-1"/,+12p; /"pin:S-2"/,+12p' local/pack/verdicts.json"""

        self.assertEqual(self.run_guard(command), {})

    def test_shell_sed_with_write_options_keeps_signature_protection(self):
        for command in ("sed -n '1p' -i pins.yaml", "sed -n '/first/,/last/w pins.yaml' notes.txt"):
            with self.subTest(command=command):
                self.assertIn("pins.yaml", self.run_guard(command)["hookSpecificOutput"]["permissionDecisionReason"])

    def test_shell_jq_cannot_redirect_output_to_protected_file(self):
        result = self.run_guard("jq . verdicts.json > pins.yaml")

        self.assertIn("pins.yaml", result["hookSpecificOutput"]["permissionDecisionReason"])

    def test_shell_allows_commit_and_push_with_log_redirection(self):
        for command in ("git add spec/change.yaml\ngit commit -m 'Align coverage baseline' > commit.log 2>&1",
                        "git commit -m 'Document how verdicts.json is read (local console)' > commit.log 2>&1",
                        "git commit --amend --no-edit > commit.log 2>&1",
                        "git push --force-with-lease origin feature > push.log 2>&1"):
            with self.subTest(command=command):
                self.assertEqual(self.run_guard(command), {})

    def test_shell_heredoc_accepts_several_markers_and_tab_indentation(self):
        command = "cat <<'FIRST' <<-\"SECOND\"\nIt's first.\nFIRST\n\tIt's second.\n\tSECOND\nprintf done"

        self.assertEqual(self.run_guard(command), {})

    def test_quoted_shell_text_is_not_a_heredoc_declaration(self):
        for command in ('''echo "text <<'NOT_A_MARKER'"''', "echo '<<' 'NOT_A_MARKER'", "echo done # <<'NOT_A_MARKER'"):
            with self.subTest(command=command):
                self.assertEqual(self.run_guard(command), {})

    def test_shell_punctuation_in_a_literal_does_not_start_a_new_command(self):
        for punctuation in ("'\n;'", "'\n'", r"\;"):
            with self.subTest(punctuation=punctuation):
                result = self.run_guard(f"python3 -c script {punctuation} cat pins.yaml")
                self.assertIn("pins.yaml", result["hookSpecificOutput"]["permissionDecisionReason"])

    def test_incomplete_heredoc_and_unclosed_shell_quotes_remain_denied(self):
        for command in ("cat <<'EOF'\nunterminated", "cat <<'EOF'\nIt's text.\nEOF\nprintf 'unterminated"):
            with self.subTest(command=command):
                self.assertEqual(self.run_guard(command)["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_shell_protects_owner_files_in_heredoc_and_following_command(self):
        for command, protected in (("python3 - <<'PY'\nopen('pins.yaml', 'w')\nPY", "pins.yaml"),
                                   ("cat <<'EOF'\nIt's data.\nEOF\necho x > approvals.yaml", "approvals.yaml"),
                                   ("cat <<'EOF' # header comment\nIt's data.\nEOF\nrm pins.yaml", "pins.yaml"),
                                   ("cat <<EOF\n$(echo x > verdicts.json)\nEOF", "verdicts.json")):
            with self.subTest(command=command):
                self.assertIn(protected, self.run_guard(command)["hookSpecificOutput"]["permissionDecisionReason"])

    def test_shell_heredoc_resolves_relative_protected_symlinks(self):
        folder = self.root / "nested"
        folder.mkdir()
        (folder / "signature alias").symlink_to(self.root / "waivers.yaml")
        command = "python3 - <<'PY'\n# It's a comment.\nopen('signature alias', 'w')\nPY"

        self.assertIn("waivers.yaml", self.run_guard(command, tool_cwd=folder.as_uri())["hookSpecificOutput"]["permissionDecisionReason"])

    def test_shell_cannot_add_ownerless_amendment(self):
        result = self.run_guard("echo 'removes_non_goals: [1]' >> change.yaml")
        self.assertIn("без решения владельца", result["hookSpecificOutput"]["permissionDecisionReason"])

    def test_post_shell_validates_untracked_draft_written_from_subdirectory(self):
        spec = self.root / "spec/change"
        spec.mkdir(parents=True)
        (spec / "change.yaml").write_text("task: KO-1\n")
        (spec / "scenarios.yaml").write_text("[]\n")
        nested = self.root / "nested"
        nested.mkdir()
        with mock.patch.object(check_draft, "draft_errors", return_value=[{"where": "scenarios.yaml", "message": "Ошибка"}]) as validate, contextlib.redirect_stderr(io.StringIO()) as error:
            code = shell_guard.check_drafts(self.event("echo [] > ../spec/change/scenarios.yaml", cwd=str(nested)))

        self.assertEqual(code, 2)
        self.assertEqual(validate.call_count, 1)
        self.assertEqual(validate.call_args.args, (spec,))
        self.assertIn("Ошибка", error.getvalue())

    def run_draft(self, cwd=None):
        event = self.event("git status", cwd=str(cwd or self.root))
        with (mock.patch("sys.stdin", io.StringIO(json.dumps(event))),
              contextlib.redirect_stdout(io.StringIO()) as output,
              contextlib.redirect_stderr(io.StringIO()) as error):
            code = codex.main("draft")
        return code, json.loads(output.getvalue()) if output.getvalue() else {}, error.getvalue()

    def test_post_shell_without_draft_is_a_no_op(self):
        (self.root / "ordinary.txt").write_text("ordinary")

        self.assertEqual(self.run_draft(), (0, {}, ""))

    def test_post_shell_outside_git_is_a_no_op(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(self.run_draft(folder), (0, {}, ""))

    def test_post_shell_reports_git_failure(self):
        calls = [subprocess.CompletedProcess(["git"], 0, f"{self.root}\n", ""),
                 subprocess.CompletedProcess(["git"], 128, "", "fatal: index file corrupt\n")]
        with mock.patch.object(shell_guard.subprocess, "run", side_effect=calls):
            code, output, error = self.run_draft()

        self.assertEqual((code, error), (0, ""))
        self.assertIn("git ls-files: fatal: index file corrupt", output["systemMessage"])

    def test_post_shell_reports_unrecognizable_validator_report(self):
        spec = self.root / "spec"
        spec.mkdir()
        (spec / "change.yaml").write_text("task: KO-1\n")
        run = subprocess.run

        def subprocess_result(command, **kwargs):
            if command[0] == "sayso":
                return subprocess.CompletedProcess(command, 0, "{}", "")
            return run(command, **kwargs)

        with mock.patch.object(check_draft.subprocess, "run", side_effect=subprocess_result):
            code, output, error = self.run_draft()

        self.assertEqual((code, error), (0, ""))
        self.assertIn(f"Не удалось проверить черновик {spec}", output["systemMessage"])
        self.assertIn("не вернул отчёт JSON с полем errors", output["systemMessage"])

    def test_cli_shell_guard_uses_native_bash_event(self):
        result = subprocess.run([sys.executable, "-m", "sayso.cli", "hook", "guard", "--codex"],
                                input=json.dumps(self.event("echo fake > approvals.yaml")), capture_output=True, text=True)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")
