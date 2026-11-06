from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

from sayso import rebase_check, rebase_merge

SCENARIOS = '''# Возврат из админки
- id: S-1-1
  title: Админ возвращает продажу
  given: продажа оплачена
  then: >-
    ответ 200,
    продажа refunded

# Старые пути
- id: S-1-2
  title: Возврат без права отклонён
  then: ответ 403
'''

DECISIONS = '''- id: D-1-1
  title: Граница возврата
  recommendation: a
'''

REBASE = {
    "affected": [{"scenario": "S-1-1", "why": "появился\n бар", "proposal": "split"},
                 {"scenario": "S-1-9", "why": "нет такого", "proposal": "keep"}],
    "new_scenarios": [{"id": "S-1-R1", "title": "Админ возвращает бар", "kind": "new", "source": "rebase"}],
    "new_decisions": [{"id": "D-1-R1", "title": "Барные правила", "recommendation": None},
                      {"id": "D-1-R2", "title": "Уже помечена", "raised": "owner"}],
}


class RebaseMergeTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.draft = Path(self.tmp.name)
        (self.draft / "scenarios.yaml").write_text(SCENARIOS)
        (self.draft / "decisions.yaml").write_text(DECISIONS)

    def tearDown(self):
        self.tmp.cleanup()

    def load(self, name):
        return {item["id"]: item for item in yaml.safe_load((self.draft / name).read_text())}

    def test_affected_scenario_gets_rebase_note_and_keeps_section_comments(self):
        _, _, missing = rebase_merge.merge(self.draft, REBASE)

        text = (self.draft / "scenarios.yaml").read_text()
        self.assertEqual(self.load("scenarios.yaml")["S-1-1"]["rebase"], {"proposal": "split", "why": "появился бар"})
        self.assertNotIn("rebase", self.load("scenarios.yaml")["S-1-2"])
        self.assertIn("    продажа refunded\n  rebase:\n    proposal: split\n    why: появился бар\n\n# Старые пути\n", text)
        self.assertEqual(missing, ["S-1-9"])

    def test_new_items_are_appended_and_decisions_marked_as_raised_by_rebase(self):
        added = rebase_merge.merge(self.draft, REBASE)[:2]

        scenarios, decisions = self.load("scenarios.yaml"), self.load("decisions.yaml")
        self.assertEqual(added, (1, 2))
        self.assertEqual(list(scenarios), ["S-1-1", "S-1-2", "S-1-R1"])
        self.assertEqual(scenarios["S-1-R1"]["source"], "rebase")
        self.assertEqual(decisions["D-1-R1"], {"id": "D-1-R1", "title": "Барные правила", "recommendation": None, "raised": "rebase"})
        self.assertEqual(decisions["D-1-R2"]["raised"], "owner")

    def test_rerun_changes_nothing(self):
        rebase_merge.merge(self.draft, REBASE)
        first = [(self.draft / name).read_text() for name in ("scenarios.yaml", "decisions.yaml")]

        added = rebase_merge.merge(self.draft, {**REBASE, "affected": [{**REBASE["affected"][0], "why": "появился бар"}]})[:2]

        self.assertEqual(added, (0, 0))
        self.assertEqual([(self.draft / name).read_text() for name in ("scenarios.yaml", "decisions.yaml")], first)

    def test_rerun_replaces_previous_rebase_note(self):
        rebase_merge.merge(self.draft, REBASE)

        rebase_merge.merge(self.draft, {"affected": [{"scenario": "S-1-1", "why": "бар уже выдан", "proposal": "change"}]})

        self.assertEqual(self.load("scenarios.yaml")["S-1-1"]["rebase"], {"proposal": "change", "why": "бар уже выдан"})
        self.assertEqual((self.draft / "scenarios.yaml").read_text().count("rebase:"), 1)


class RebaseCheckTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.git("init", "-q", "-b", "master")
        self.commit("base", {"app/Refund.scala": "1", "conf/routes": "1", "app/Other.kt": "1"})
        self.base = self.git("rev-parse", "HEAD").strip()
        self.git("checkout", "-q", "-b", "feature")
        self.commit("feature", {"app/Other.kt": "2"})
        self.git("checkout", "-q", "master")
        self.commit("KO-2 | Add bar", {"app/Refund.scala": "2", "conf/routes": "2", "app/Bar.kt": "1"})
        self.commit("KO-3 | Touch other", {"app/Other.kt": "3"})
        self.change = {"touches": ["возврат (app/Refund.scala:10-20, conf/routes:7)", "маршрут POST /api/v1/sale/:id/refund"]}

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args):
        return subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=self.root,
                              capture_output=True, text=True, check=True).stdout

    def commit(self, message, files):
        for name, text in files.items():
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_text(text)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)

    def sha(self, ref):
        return self.git("rev-parse", "--short", ref).strip()

    def test_report_crosses_touches_and_branch_files_with_master_commits(self):
        text = rebase_check.report(self.root, self.change, self.base, "master", "feature")

        bar, other = f"{self.sha('master~1')} KO-2 | Add bar", f"{self.sha('master')} KO-3 | Touch other"
        self.assertEqual(text, "\n".join([
            "## capability-спеки между базами", "нет данных: спек capability нет", "",
            "## touches ∩ master после базы", "app/Refund.scala", f"    {bar}", "conf/routes", f"    {bar}", "",
            "## capability по files.yaml ∩ master после базы", "нет", "",
            "## файлы ветки ∩ master после базы (конфликт или взаимодействие при ребейзе)", "app/Other.kt", f"    {other}", "",
            "## master после базы вне спеки и ветки, по коммитам", bar, "    app/Bar.kt", ""]))

    def test_without_branch_all_other_master_files_are_listed_by_commit(self):
        text = rebase_check.report(self.root, {"touches": []}, self.base, "master")

        self.assertTrue(text.startswith("## capability-спеки между базами\nнет данных: спек capability нет\n\n## touches ∩ master после базы\nнет\n\n## capability по files.yaml ∩ master после базы\nнет\n\n"
                                        "## master после базы вне спеки и ветки, по коммитам\n"))
        self.assertIn("    app/Other.kt\n", text)
        self.assertNotIn("файлы ветки", text)

    def test_capability_files_changed_in_master_are_listed_and_capability_without_files_yaml_has_no_data(self):
        (self.root / "spec/refunds").mkdir(parents=True)
        (self.root / "spec/refunds/files.yaml").write_text("files: [app/Bar.kt, app/Gone.kt]\n")

        text = rebase_check.report(self.root, {"touches": [{"refunds": "возврат не меняется"}, "orders: заказы"]}, self.base, "master")

        bar = f"{self.sha('master~1')} KO-2 | Add bar"
        self.assertIn("\n".join(["## capability по files.yaml ∩ master после базы", "### refunds", "app/Bar.kt", f"    {bar}",
                                 "### orders", "нет данных: files.yaml нет", ""]), text)
        self.assertNotIn("    app/Bar.kt", text.split("## master после базы")[1])

    def spec(self, ref, name):
        return rebase_check.spec_section(self.root, {"touches": ["refunds: возврат"]}, ref, "master")[1:]

    def write_spec(self, scenarios, decisions=None):
        files = {"spec/refunds/scenarios.yaml": yaml.safe_dump(scenarios, allow_unicode=True)}
        if decisions is not None:
            files["spec/refunds/decisions.yaml"] = yaml.safe_dump(decisions, allow_unicode=True)
        self.commit("spec", files)
        return self.git("rev-parse", "HEAD").strip()

    def test_capability_absent_in_old_base_is_listed_as_new_with_items(self):
        self.commit("other spec", {"spec/bar/scenarios.yaml": yaml.safe_dump([{"id": "S-2-1", "title": "Бар продаёт"}], allow_unicode=True),
                                   "spec/changes/KO-9/scenarios.yaml": yaml.safe_dump([{"id": "S-9-1", "title": "В работе"}]),
                                   "spec/config.yaml": "test_index: null\n"})

        lines = rebase_check.spec_section(self.root, {"touches": []}, self.base, "master")

        self.assertEqual(lines, ["## capability-спеки между базами", "### bar — новая", "сценариев: 1, решений: 0", "    S-2-1 Бар продаёт"])

    def test_capability_from_touches_is_marked_in_heading(self):
        self.write_spec([{"id": "S-1-1", "title": "Возврат"}], [{"id": "D-1-1", "title": "Граница", "chosen": "a"}])

        self.assertEqual(self.spec(self.base, "refunds"), ["### refunds — новая (в touches)", "сценариев: 1, решений: 1",
                                                           "    S-1-1 Возврат", "    D-1-1 Граница"])

    def test_added_item_is_listed_under_added(self):
        old = self.write_spec([{"id": "S-1-1", "title": "Возврат"}])
        self.write_spec([{"id": "S-1-1", "title": "Возврат"}, {"id": "S-2-1", "title": "Возврат бара"}])

        self.assertEqual(self.spec(old, "refunds"), ["### refunds (в touches)", "добавлено:", "    S-2-1 Возврат бара"])

    def test_changed_then_is_listed_and_tests_change_is_ignored(self):
        old = self.write_spec([{"id": "S-1-1", "title": "Возврат", "then": "ответ 200"}, {"id": "S-1-2", "title": "Отказ"}])
        self.write_spec([{"id": "S-1-1", "title": "Возврат", "then": "ответ 202"},
                         {"id": "S-1-2", "title": "Отказ", "tests": [{"name": "t"}], "signed": {"by": "owner"}}])

        self.assertEqual(self.spec(old, "refunds"), ["### refunds (в touches)", "изменён текст:", "    S-1-1 Возврат"])

    def test_item_that_got_superseded_by_is_listed_with_replacement(self):
        old = self.write_spec([{"id": "S-1-1", "title": "Возврат", "superseded_by": None}])
        self.write_spec([{"id": "S-1-1", "title": "Возврат", "superseded_by": "S-2-1"}, {"id": "S-2-1", "title": "Возврат частями"}])

        self.assertEqual(self.spec(old, "refunds"), ["### refunds (в touches)", "добавлено:", "    S-2-1 Возврат частями",
                                                     "замещено:", "    S-1-1 Возврат — замещён S-2-1"])

    def test_unchanged_capabilities_give_none(self):
        self.write_spec([{"id": "S-1-1", "title": "Возврат"}])

        self.assertEqual(self.spec("master", "refunds"), ["нет"])

    def test_new_capability_items_are_cut_to_limit(self):
        self.write_spec([{"id": f"S-1-{n}", "title": "Возврат"} for n in range(45)])

        lines = self.spec(self.base, "refunds")

        self.assertEqual(len(lines), rebase_check.ITEM_LIMIT + 3)
        self.assertEqual(lines[-1], "    … и ещё 5")

    def test_outside_section_is_cut_to_limit(self):
        commits = [(f"abc{n} commit {n}", [f"app/F{n}.kt"]) for n in range(50)]

        lines = rebase_check.outside_section(commits, set())

        self.assertEqual(len(lines), rebase_check.OUTSIDE_LIMIT + 2)
        self.assertEqual(lines[-1], "… и ещё строк: 20")


if __name__ == "__main__":
    unittest.main()
