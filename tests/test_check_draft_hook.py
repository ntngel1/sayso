import contextlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

import yaml

from sayso import validate
from tests.test_draft_check import ASSUMPTIONS, CHANGE, DECISIONS, SCENARIOS, edited

HOOK = Path(__file__).parent.parent / "src" / "sayso" / "hooks" / "check_draft.py"
SPEC = importlib.util.spec_from_file_location("check_draft", HOOK)
check_draft = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(check_draft)


def real_validator(command, **_):
    report = validate.check_draft(command[4])
    return subprocess.CompletedProcess(command, int(bool(report.errors)), stdout=report.json(), stderr="")


class CheckDraftHookTests(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name).resolve()
        self.draft = self.repo / "spec" / "changes" / "KO-7"
        self.draft.mkdir(parents=True)
        self.write(SCENARIOS)

    def write(self, scenarios):
        files = {"change.yaml": CHANGE, "scenarios.yaml": scenarios, "decisions.yaml": DECISIONS, "assumptions.yaml": ASSUMPTIONS}
        for name, data in files.items():
            (self.draft / name).write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False))

    def run_hook(self, file_path, runner=real_validator, dsh=False):
        event = {"tool_name": "Edit", "tool_input": {"file_path": str(file_path)}, "cwd": str(self.repo)}
        with (mock.patch.object(check_draft.subprocess, "run", side_effect=runner),
              mock.patch("sys.stdin", io.StringIO(json.dumps(event))), contextlib.redirect_stdout(io.StringIO()) as out):
            code = check_draft.main(dsh=dsh)
        return code, json.loads(out.getvalue()) if out.getvalue().strip() else None

    def broken(self):
        self.write(edited(SCENARIOS, "S-7-2", negative_of=None))

    def test_file_outside_draft_stays_silent(self):
        self.broken()
        (self.repo / "Service.kt").write_text("")

        self.assertEqual(self.run_hook(self.repo / "Service.kt"), (0, None))

    def test_clean_draft_stays_silent(self):
        self.assertEqual(self.run_hook(self.draft / "scenarios.yaml"), (0, None))

    def test_draft_with_error_blocks_with_where_and_message(self):
        self.broken()

        code, output = self.run_hook(self.draft / "scenarios.yaml")

        self.assertEqual((code, output["decision"]), (0, "block"))
        self.assertEqual(output["reason"].splitlines()[:2], ["Черновик спеки с ошибками после правки scenarios.yaml, исправь до следующего шага:",
                                                            "scenarios.yaml:S-7-1: new без негативного брата: ни один сценарий не ссылается на него через negative_of"])

    def test_relative_path_is_resolved_against_cwd(self):
        self.broken()

        _, output = self.run_hook("spec/changes/KO-7/scenarios.yaml")

        self.assertEqual(output["decision"], "block")

    def test_more_than_twelve_errors_are_cut_with_count(self):
        errors = [{"where": f"scenarios.yaml:S-7-{index}", "message": "ошибка"} for index in range(15)]
        runner = lambda command, **_: subprocess.CompletedProcess(command, 1, stdout=json.dumps({"errors": errors, "warnings": []}), stderr="")

        _, output = self.run_hook(self.draft / "scenarios.yaml", runner=runner)

        lines = output["reason"].splitlines()
        self.assertEqual((len(lines), lines[12], lines[-1]), (14, "scenarios.yaml:S-7-11: ошибка", "и ещё 3"))

    def test_missing_sayso_reports_checker_failure(self):
        self.broken()

        code, output = self.run_hook(self.draft / "scenarios.yaml", runner=FileNotFoundError("sayso"))
        self.assertEqual(code, 0)
        self.assertNotIn("decision", output)
        self.assertIn("Не удалось проверить черновик", output["systemMessage"])
        self.assertIn("sayso", output["systemMessage"])

    def test_failing_validator_reports_checker_failure(self):
        self.broken()
        runner = lambda command, **_: subprocess.CompletedProcess(command, 2, stdout="", stderr="Traceback")

        code, output = self.run_hook(self.draft / "scenarios.yaml", runner=runner)
        self.assertEqual(code, 0)
        self.assertNotIn("decision", output)
        self.assertIn("Не удалось проверить черновик", output["systemMessage"])
        self.assertIn("Traceback", output["systemMessage"])

    def test_dsh_gets_validator_failure_as_post_tool_context(self):
        file_path = self.draft / "scenarios.yaml"

        code, output = self.run_hook(file_path, runner=FileNotFoundError("sayso"), dsh=True)

        self.assertEqual(code, 0)
        self.assertNotIn("decision", output)
        self.assertEqual(output["hookSpecificOutput"]["hookEventName"], "PostToolUse")
        self.assertIn("Не удалось проверить черновик", output["hookSpecificOutput"]["additionalContext"])


if __name__ == "__main__":
    unittest.main()
