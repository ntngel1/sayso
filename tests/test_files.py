import contextlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

from sayso import files

SIGNED = {"by": "anna", "at": "2026-11-01T10:00", "hash": "abc"}
DECISIONS = [
    {"id": "D-0-1", "title": "Граница возврата", "kind": "fork", "options": [{"id": "a", "text": "до сборки"}, {"id": "b", "text": "5 минут"}],
     "chosen": "a", "note": "только для UCS", "signed": SIGNED},
    {"id": "D-0-2", "title": "Кто проверяет права", "kind": "rule", "options": [{"id": "a", "text": "контроллер"}, {"id": "b", "text": "сервис"}],
     "chosen": "b", "signed": SIGNED},
    {"id": "D-0-3", "title": "Старое правило", "kind": "rule", "chosen": "a", "superseded_by": "D-0-2", "signed": SIGNED},
    {"id": "D-0-4", "title": "Своё решение", "chosen": "own", "own": "отвечать 409", "signed": SIGNED},
]


class FilesFixture(unittest.TestCase):

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.git("init", "-q")
        self.write("app/Refund.scala", "1")
        self.write("app/Order.scala", "1")
        self.write("app/Other.scala", "1")
        self.write("spec/refunds/files.yaml", "files: [app/Refund.scala, app/Gone.scala]\n")
        self.write("spec/orders/files.yaml", "files: [app/Order.scala]\n")
        self.write("spec/refunds/decisions.yaml", yaml.safe_dump(DECISIONS, allow_unicode=True))
        self.base = self.commit()
        self.write("app/Refund.scala", "2")
        self.write("app/Order.scala", "2")
        self.write("app/Other.scala", "2")
        self.commit()
        self.spec = self.root / "spec/changes/KO-1"
        self.write("spec/changes/KO-1/change.yaml", f"task: KO-1\nbase: {self.base}\ntouches:\n  - refunds: возврат билетов не меняется\n")

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.root), *args], capture_output=True, text=True, check=True).stdout

    def write(self, path, text):
        (self.root / path).parent.mkdir(parents=True, exist_ok=True)
        (self.root / path).write_text(text)

    def commit(self):
        self.git("add", "-A")
        self.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "next")
        return self.git("rev-parse", "HEAD").strip()

    def run_files(self, *argv):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = files.main([*argv, "--repo", str(self.root)])
        self.assertEqual(code, 0)
        return out.getvalue()


class TouchedTests(FilesFixture):

    def test_touched_lists_capability_files_and_marks_capability_outside_touches(self):
        text = self.run_files("touched", "--spec", str(self.spec))

        self.assertEqual(text, "orders: задето файлов 1 — вне touches\n  app/Order.scala\nrefunds: задето файлов 1\n  app/Refund.scala\n")

    def test_touched_json_gives_capabilities_with_files_and_touches_flag(self):
        facts = json.loads(self.run_files("touched", "--spec", str(self.spec), "--json"))

        self.assertEqual(facts, {"capabilities": [{"name": "orders", "files": ["app/Order.scala"], "in_touches": False},
                                                  {"name": "refunds", "files": ["app/Refund.scala"], "in_touches": True}]})

    def test_touched_leaves_out_own_task_files_and_counts_merged_task(self):
        self.write("spec/changes/KO-1/files.yaml", "files: [app/Other.scala]\n")
        self.write("spec/changes/KO-9/change.yaml", "task: KO-9\ncapability: bar\n")
        self.write("spec/changes/KO-9/files.yaml", "files: [app/Other.scala]\n")

        text = self.run_files("touched", "--spec", str(self.spec))

        self.assertEqual(text, "bar: задето файлов 1 — вне touches\n  app/Other.scala\norders: задето файлов 1 — вне touches\n  app/Order.scala\n"
                               "refunds: задето файлов 1\n  app/Refund.scala\n")

    def test_touched_without_capability_files_in_diff_says_so(self):
        text = self.run_files("touched", "--spec", str(self.spec), "--base", "HEAD")

        self.assertEqual(text, "Файлы capability не задеты\n")


class RulesTests(FilesFixture):

    def test_rules_come_first_with_chosen_option_text_and_superseded_are_left_out(self):
        text = self.run_files("rules", "app/Refund.scala")

        self.assertEqual(text, "\n".join(["refunds:", "  Правила:", "    D-0-2 Кто проверяет права — b: сервис",
                                          "  Решения:", "    D-0-1 Граница возврата — a: до сборки (note: только для UCS)",
                                          "    D-0-4 Своё решение — own: отвечать 409", ""]))

    def test_rules_json_gives_rules_and_decisions_by_capability(self):
        facts = json.loads(self.run_files("rules", str(self.root / "app/Refund.scala"), "--json"))

        self.assertEqual(facts["capabilities"][0]["name"], "refunds")
        self.assertEqual(facts["capabilities"][0]["rules"], [{"id": "D-0-2", "title": "Кто проверяет права", "chosen": "b", "text": "сервис"}])
        self.assertEqual([item["id"] for item in facts["capabilities"][0]["decisions"]], ["D-0-1", "D-0-4"])

    def test_file_of_no_capability_has_no_rules(self):
        self.assertEqual(self.run_files("rules", "app/Other.scala", "app/Order.scala"), "Правил нет\n")


if __name__ == "__main__":
    unittest.main()
