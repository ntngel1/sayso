import contextlib
import io
from pathlib import Path
import shutil
import tempfile
import unittest

import yaml

from sayso import archive, validate
from test_task import TaskFixture

EXTRA = """- id: S-1-3
  title: Старый возврат не ломаем
  given: продажа оплачена
  when: покупатель отменяет
  then: ответ 200
  kind: guard
  risk: medium
  source: jira
- id: S-1-4
  title: Возврат вторым способом
  given: выбран способ b
  when: админ вызывает возврат
  then: ответ 202
  kind: new
  risk: medium
  source: jira
  requires: {decision: D-1-1, option: b}
- id: S-1-5
  title: Лишний сценарий
  given: что-то
  when: что-то
  then: что-то
  kind: new
  risk: low
  source: agent-proposal
- id: S-1-6
  title: Раздел Kinoplan отвечает
  given: токен Kinoplan
  when: Backend запрашивает список
  then: ответ 200
  kind: changed
  risk: medium
  source: owner
  amendment: AM-1-1
  replaces: S-0-1
"""
ASSUMPTION = [{"id": "A-1-1", "title": "Касса меняет статус", "assumption": "касса меняет Status при сборке", "system": "касса",
               "status": "confirmed", "severity": "high", "evidence": "Смена статуса при сборке зафиксирована в checks/order-status.json"}]
CANDIDATE_LIST = {"dimensions": [{"name": "права", "values": ["нет права", "есть право"], "origin": "both"}],
                  "cells": [{"cell": "любой × нет права", "scenarios": ["S-1-2"]}],
                  "candidate_na": [{"cell": "допродажа", "reason": "не поддерживаются"}]}
CANDIDATE_MAP = {"capability": "kinoplan", "dimensions": {"request": ["list", "card"], "auth": ["token_ok"]},
                 "cells": [{"request": "*", "auth": "token_ok", "scenario": "S-1-6"},
                           {"request": ["list", "card"], "scenario": "n/a", "reason": "проверить"}]}


class ArchiveFixture(TaskFixture):

    def setUp(self):
        super().setUp()
        scenarios = (self.spec / "scenarios.yaml").read_text().replace(
            "  source: jira\n", "  source: jira\n  tests:\n    - {repo: online, module: ok-admin, suite: controllers.RefundSpec, name: S-1-1 админ возвращает продажу}\n", 1)
        (self.spec / "scenarios.yaml").write_text(scenarios + EXTRA)
        (self.spec / "assumptions.yaml").write_text(yaml.safe_dump(ASSUMPTION, allow_unicode=True))
        self.capabilities = self.root / "spec"

    def sign_all(self):
        self.sign([*self.closed_forks(), *[self.signature(item_id, verdict="approved") for item_id in ("S-1-1", "S-1-2", "S-1-6", "A-1-1")],
                   self.signature("S-1-5", verdict="rejected", note="не нужен")])

    def run_archive(self, *flags):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = archive.main(["--spec", str(self.spec), "--capability", "refunds", "--amendment-capability", "AM-1-1=kinoplan", *flags])
        self.output = out.getvalue()
        return code

    def read(self, capability, name):
        return yaml.safe_load((self.capabilities / capability / name).read_text())

    def candidates(self):
        paths = []
        for name, data in (("a.yaml", CANDIDATE_LIST), ("b.yaml", CANDIDATE_MAP)):
            (self.root / name).write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False))
            paths += ["--matrix-candidate", str(self.root / name)]
        return paths


class ArchiveTests(ArchiveFixture):

    def test_signed_items_go_into_new_capabilities_with_folded_signatures_and_change_is_removed(self):
        self.sign_all()

        code = self.run_archive(*self.candidates())

        scenarios = self.read("refunds", "scenarios.yaml")
        self.assertEqual(code, 0)
        self.assertEqual([item["id"] for item in scenarios], ["S-1-1", "S-1-2"])
        self.assertEqual((scenarios[0]["since"], scenarios[0]["signed"]["by"], scenarios[0]["tests"][0]["suite"]), ("KO-1", "anna", "controllers.RefundSpec"))
        self.assertEqual([item["id"] for item in self.read("kinoplan", "scenarios.yaml")], ["S-1-6"])
        decision = self.read("refunds", "decisions.yaml")[0]
        self.assertEqual((decision["id"], decision["chosen"], decision["chosen_via"], sorted(decision["signed"])), ("D-1-1", "a", "manual", ["at", "by", "hash"]))
        self.assertEqual(self.read("refunds", "assumptions.yaml")[0]["signed"]["verdict"], "approved")
        for line in ("S-1-3 — guard: после мержа не нужен", "S-1-4 — выпал: D-1-1 = a", "S-1-5 — отклонён владельцем"):
            self.assertIn(f"Не архивируется: {line}", self.output)
        self.assertFalse(self.spec.exists())

    def test_unverified_high_assumption_blocks_archive_until_risk_is_accepted_and_the_mark_is_folded(self):
        (self.spec / "assumptions.yaml").write_text(yaml.safe_dump([{**ASSUMPTION[0], "status": "unverified", "verify_by": "probe-stage"}], allow_unicode=True))
        self.sign_all()
        blocked = self.run_archive("--dry-run")
        blocked_output = self.output
        self.sign([*[entry for entry in yaml.safe_load((self.spec / "approvals.yaml").read_text()) if entry["id"] != "A-1-1"],
                   self.signature("A-1-1", verdict="approved", accept_risk=True, note="стенда нет")])

        code = self.run_archive()

        self.assertEqual(blocked, 1)
        self.assertIn("A-1-1: допущение high не проверено, риск не принят", blocked_output)
        self.assertEqual(code, 0)
        signed = self.read("refunds", "assumptions.yaml")[0]["signed"]
        self.assertEqual((signed["verdict"], signed["accept_risk"], signed["note"]), ("approved", True, "стенда нет"))

    def test_abandoned_change_is_not_archived_even_dry_run(self):
        self.sign_all()
        change = self.spec / "change.yaml"
        data = yaml.safe_load(change.read_text()) if change.exists() else {}
        change.write_text(yaml.safe_dump({**data, "abandoned": {"at": "2026-11-06", "by": "kirill", "reason": "закрыта продуктом"}}, allow_unicode=True))

        code = self.run_archive("--dry-run")

        self.assertEqual(code, 1)
        self.assertEqual(self.output, "Архивировать нельзя, изменение брошено 2026-11-06, kirill: закрыта продуктом\n")
        self.assertTrue(self.spec.exists())

    def test_matrix_candidates_of_both_formats_merge_by_dimension_and_get_mandatory_dimensions(self):
        self.sign_all()

        self.run_archive(*self.candidates())

        refunds, kinoplan = self.read("refunds", "matrix.yaml"), self.read("kinoplan", "matrix.yaml")
        self.assertEqual([dimension["name"] for dimension in refunds["dimensions"]],
                         ["права", *[name for name, _ in archive.MANDATORY_DIMENSIONS]])
        self.assertEqual(refunds["cells"], [{"cell": "любой × нет права", "scenarios": ["S-1-2"]}, {"cell": "допродажа", "na": "не поддерживаются"}])
        self.assertEqual(kinoplan["dimensions"][0], {"name": "request", "values": ["list", "card"]})
        self.assertEqual(kinoplan["cells"], [{"cell": "request=* × auth=token_ok", "scenarios": ["S-1-6"]}, {"cell": "request=list/card", "na": "проверить"}])

    def test_existing_capability_keeps_its_items_replaces_same_ids_and_marks_superseded(self):
        self.sign_all()
        (self.capabilities / "kinoplan").mkdir()
        (self.capabilities / "kinoplan" / "scenarios.yaml").write_text(yaml.safe_dump([
            {"id": "S-0-1", "title": "Список из cashbox-admin", "tests": [{"suite": "OldSpec", "name": "S-0-1 список"}]}], allow_unicode=True))
        (self.capabilities / "refunds").mkdir()
        (self.capabilities / "refunds" / "scenarios.yaml").write_text(yaml.safe_dump([{"id": "S-0-9", "title": "Старое"}, {"id": "S-1-1", "title": "прежний"}],
                                                                                    allow_unicode=True))
        (self.capabilities / "refunds" / "matrix.yaml").write_text(yaml.safe_dump({"dimensions": [{"name": "права", "values": ["гость"]}],
                                                                                   "cells": [{"cell": "старая", "na": "так было"}]}, allow_unicode=True))

        self.run_archive(*self.candidates())

        kinoplan, refunds = self.read("kinoplan", "scenarios.yaml"), self.read("refunds", "scenarios.yaml")
        self.assertEqual([(item["id"], item.get("superseded_by")) for item in kinoplan], [("S-0-1", "S-1-6"), ("S-1-6", None)])
        self.assertIn("Предупреждение: S-0-1: замещён S-1-6, а тесты у него остались: 1", self.output)
        self.assertEqual([(item["id"], item["title"]) for item in refunds], [("S-0-9", "Старое"), ("S-1-1", "Админ возвращает продажу"), ("S-1-2", "Возврат без права отклонён")])
        matrix = self.read("refunds", "matrix.yaml")
        self.assertEqual((matrix["dimensions"][0], [cell["cell"] for cell in matrix["cells"]]),
                         ({"name": "права", "values": ["гость", "нет права", "есть право"]}, ["старая", "любой × нет права", "допродажа"]))

    def test_replaced_scenario_of_capability_outside_the_change_gets_superseded_by_and_nothing_else_there_changes(self):
        self.sign_all()
        (self.capabilities / "orders").mkdir()
        (self.capabilities / "orders" / "scenarios.yaml").write_text(yaml.safe_dump([{"id": "S-0-1", "title": "Список"}, {"id": "S-0-2", "title": "Карточка"}],
                                                                                   allow_unicode=True))

        self.run_archive()

        self.assertEqual(self.read("orders", "scenarios.yaml"), [{"id": "S-0-1", "title": "Список", "superseded_by": "S-1-6"}, {"id": "S-0-2", "title": "Карточка"}])
        self.assertEqual(sorted(path.name for path in (self.capabilities / "orders").iterdir()), ["scenarios.yaml"])
        self.assertIn("orders: только superseded_by у замещённых", self.output)

    def test_replaces_of_missing_scenario_is_a_warning(self):
        self.sign_all()

        code = self.run_archive()

        self.assertEqual(code, 0)
        self.assertIn("Предупреждение: S-1-6: замещаемого S-0-1 нет ни в capability, ни в изменении", self.output)

    def test_dry_run_prints_the_plan_and_writes_nothing(self):
        self.sign_all()

        code = self.run_archive("--dry-run")

        self.assertEqual(code, 0)
        self.assertIn("refunds (новая): сценариев 2, решений 2, допущений 1", self.output)
        self.assertIn("kinoplan (новая): сценариев 1, решений 0, допущений 0", self.output)
        self.assertIn("Ничего не записано (--dry-run)", self.output)
        self.assertFalse((self.capabilities / "refunds").exists())
        self.assertTrue(self.spec.exists())

    def test_unsigned_items_and_open_forks_block_archive_as_decision_debt(self):
        self.sign([self.closed_forks()[1], self.signature("S-1-1", verdict="approved")])

        code = self.run_archive()

        self.assertEqual(code, 1)
        for line in ("D-1-1: открытая развилка", "S-1-2: сценарий без действующей подписи", "S-1-4: сценарий без действующей подписи (ждёт D-1-1)",
                     "A-1-1: допущение без действующей подписи"):
            self.assertIn(line, self.output)
        self.assertIn("долг решений (6)", self.output)
        self.assertFalse((self.capabilities / "refunds").exists())
        self.assertTrue(self.spec.exists())

    def test_keep_leaves_the_change_folder(self):
        self.sign_all()

        self.run_archive("--keep")

        self.assertTrue(self.spec.exists())
        self.assertTrue((self.capabilities / "refunds" / "scenarios.yaml").exists())


class FilesTests(ArchiveFixture):

    def change_task(self):
        self.write("spec/changes/KO-1/change.yaml", f"task: KO-1\nbase: {self.head}\nrepos: [online]\n")
        for path in ("ok_admin/app/Refund.scala", "docs/refunds.md", "local/notes.txt", "ok_admin/test/controllers/OtherSpec.scala"):
            self.write(path, "1")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "change")
        self.head = self.git("rev-parse", "HEAD").strip()
        self.sign_all()

    def test_task_pack_writes_task_files_and_signed_scenario_tests_into_the_task_folder(self):
        self.change_task()

        self.build_task()

        self.assertEqual(yaml.safe_load((self.spec / "files.yaml").read_text()),
                         {"files": ["ok_admin/app/Refund.scala", "ok_admin/test/controllers/RefundSpec.scala"]})
        self.assertIn("files.yaml задачи: файлов 2", self.output)

    def test_task_pack_does_not_rewrite_the_same_task_files(self):
        self.change_task()
        self.build_task()
        before = (self.spec / "files.yaml").stat().st_mtime_ns

        self.build_task()

        self.assertEqual((self.spec / "files.yaml").stat().st_mtime_ns, before)

    def test_task_pack_without_base_writes_no_task_files(self):
        self.build_task()

        self.assertFalse((self.spec / "files.yaml").exists())
        self.assertIn("files.yaml задачи не пишется: нет base в change.yaml", self.output)

    def test_archive_puts_task_files_of_the_folder_into_every_capability_of_the_change(self):
        self.sign_all()
        self.write("spec/changes/KO-1/files.yaml", "files: [ok_admin/app/Refund.scala]\n")

        self.run_archive()

        self.assertEqual((self.read("refunds", "files.yaml"), self.read("kinoplan", "files.yaml")),
                         ({"files": ["ok_admin/app/Refund.scala"]}, {"files": ["ok_admin/app/Refund.scala"]}))
        self.assertIn("files.yaml: файлов задачи 1 → refunds, kinoplan", self.output)

    def test_archive_merges_files_with_existing_list(self):
        self.sign_all()
        self.write("spec/changes/KO-1/files.yaml", "files: [ok_admin/app/Refund.scala]\n")
        self.write("spec/refunds/files.yaml", "files: [app/Old.scala, ok_admin/app/Refund.scala]\n")

        self.run_archive()

        self.assertEqual(self.read("refunds", "files.yaml")["files"], ["app/Old.scala", "ok_admin/app/Refund.scala"])

    def test_archive_without_task_files_takes_files_of_commits_that_touched_the_task_folder(self):
        self.change_task()

        self.run_archive()

        self.assertEqual(self.read("refunds", "files.yaml")["files"], ["ok_admin/app/Refund.scala", "ok_admin/test/controllers/OtherSpec.scala",
                                                                      "ok_admin/test/controllers/RefundSpec.scala"])

    def test_archive_outside_git_warns_instead_of_failing(self):
        self.sign_all()
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        shutil.copytree(self.root / "spec", Path(outside.name) / "spec")
        self.spec = Path(outside.name) / "spec/changes/KO-1"

        code = self.run_archive("--dry-run")

        self.assertEqual(code, 0)
        self.assertIn("Предупреждение: в папке задачи нет files.yaml, а файлы её коммитов не собраны — files.yaml capability не пополняется", self.output)


class CapabilityOfChangeTests(ArchiveFixture):

    def test_archive_takes_capabilities_from_change_yaml(self):
        self.sign_all()
        change = yaml.safe_load((self.spec / "change.yaml").read_text())
        change["amendments"] = [{"id": "AM-1-1", "at": "2026-11-04", "what": "раздел Kinoplan", "removes_non_goals": [], "capability": "kinoplan"}]
        (self.spec / "change.yaml").write_text(yaml.safe_dump(change, allow_unicode=True))

        with contextlib.redirect_stdout(io.StringIO()):
            code = archive.main(["--spec", str(self.spec)])

        self.assertEqual(code, 0)
        self.assertEqual([item["id"] for item in self.read("refunds", "scenarios.yaml")], ["S-1-1", "S-1-2"])
        self.assertEqual([item["id"] for item in self.read("kinoplan", "scenarios.yaml")], ["S-1-6"])

    def test_archive_without_capability_anywhere_takes_task_name(self):
        self.sign_all()
        (self.spec / "change.yaml").write_text("task: KO-1\n")

        with contextlib.redirect_stdout(io.StringIO()) as out:
            archive.main(["--spec", str(self.spec), "--dry-run"])

        self.assertIn("capability нет ни в change.yaml, ни в --capability — берётся имя задачи: ko-1", out.getvalue())
        self.assertIn("ko-1 (новая): сценариев 3", out.getvalue())


class SupersedeTests(unittest.TestCase):

    def test_item_replaced_by_one_routed_to_another_capability_gets_superseded_by(self):
        empty = {"scenario": [], "assumption": []}
        written = {"refunds": {**empty, "decision": [{"id": "D-8"}]}, "kinoplan": {**empty, "decision": [{"id": "D-51", "supersedes": "D-8"}]}}
        targets = {name: {**empty, "decision": list(files["decision"])} for name, files in written.items()}
        warnings = []

        archive.apply_supersedes(written, targets, warnings)

        self.assertEqual((written["refunds"]["decision"], warnings), ([{"id": "D-8", "superseded_by": "D-51"}], []))

    def test_item_already_superseded_by_other_task_is_overwritten_with_a_warning(self):
        empty = {"decision": [], "assumption": []}
        written = {"orders": {**empty, "scenario": [{"id": "S-6-1", "superseded_by": "S-8-2"}]},
                   "refunds": {**empty, "scenario": [{"id": "S-7-4", "replaces": "S-6-1"}]}}
        targets = {"refunds": {**empty, "scenario": list(written["refunds"]["scenario"])}}
        warnings = []

        archive.apply_supersedes(written, targets, warnings)

        self.assertEqual(written["orders"]["scenario"], [{"id": "S-6-1", "superseded_by": "S-7-4"}])
        self.assertEqual(warnings, ["S-6-1 уже замещён S-8-2: другая задача переписала его раньше, S-7-4 перезаписал superseded_by — "
                                    "замещай S-8-2 или открой развилку"])


class CapabilityValidateTests(ArchiveFixture):

    def test_scenario_without_tests_or_with_missing_test_is_an_error(self):
        self.sign_all()
        self.run_archive()
        path = self.capabilities / "refunds" / "scenarios.yaml"
        scenarios = yaml.safe_load(path.read_text())
        scenarios.append({**scenarios[0], "id": "S-1-7", "tests": [{"module": "ok-admin", "suite": "controllers.RefundSpec", "name": "S-1-7 нет такого"}]})
        path.write_text(yaml.safe_dump(scenarios, allow_unicode=True))

        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = validate.main(["capability", "--spec", str(self.capabilities / "refunds"), "--repo", str(self.root)])

        self.assertEqual(code, 1)
        self.assertIn("scenarios.yaml:S-1-2: нет ни одного теста", out.getvalue())
        self.assertIn("scenarios.yaml:S-1-7: тест controllers.RefundSpec «S-1-7 нет такого» не найден в worktree", out.getvalue())
        self.assertNotIn("S-1-1:", out.getvalue())


if __name__ == "__main__":
    unittest.main()
