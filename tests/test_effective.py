import contextlib
import io
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import yaml

from sayso import approvals, archive, effective, files, validate

OLD = [{"id": "S-0-1", "title": "Бар продаёт по билету", "given": "билет", "when": "заказ", "then": "ответ 200", "kind": "new"}]
OLD_DECISIONS = [{"id": "D-0-1", "title": "Кто проверяет права", "kind": "rule", "chosen": "a", "options": [{"id": "a", "text": "контроллер"}]}]
SCENARIOS = [
    {"id": "S-9-1", "title": "Бар продаёт без билета", "given": "нет билета", "when": "заказ", "then": "ответ 200", "kind": "new", "risk": "medium"},
    {"id": "S-9-2", "title": "Бар продаёт по коду", "given": "код", "when": "заказ", "then": "ответ 201", "kind": "changed", "risk": "medium", "replaces": "S-0-1"},
    {"id": "S-9-3", "title": "Возврат не ломаем", "given": "возврат", "when": "отмена", "then": "ответ 200", "kind": "guard", "risk": "medium"},
    {"id": "S-9-4", "title": "Лишний", "given": "что-то", "when": "что-то", "then": "ответ 500", "kind": "new", "risk": "low"},
]
DECISIONS = [{"id": "D-9-1", "title": "Права проверяет сервис", "question": "кто проверяет", "kind": "rule", "supersedes": "D-0-1",
              "options": [{"id": "a", "text": "сервис", "consequence": "одно"}, {"id": "b", "text": "контроллер", "consequence": "другое"}]}]
SIGNED = {"S-9-1": {"verdict": "approved"}, "S-9-2": {"verdict": "approved"}, "S-9-4": {"verdict": "rejected"},
          "D-9-1": {"chosen": "a", "chosen_via": "manual"}}


class EffectiveFixture(unittest.TestCase):

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve() / "repo"
        self.root.mkdir()
        self.git("init", "-q", "-b", "master")
        self.spec_root = self.root / "spec"
        self.write("spec/orders/scenarios.yaml", OLD)
        self.write("spec/orders/decisions.yaml", OLD_DECISIONS)
        self.write("app/Old.scala", "1")
        self.commit("base")
        self.merged("KO-9", {"task": "KO-9", "capability": "bar"})
        self.write("app/Bar.scala", "1")
        self.write("docs/bar.md", "1")
        self.commit("KO-9 | Bar without ticket")

    def git(self, *args, cwd=None):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd or self.root,
                              capture_output=True, text=True, check=True).stdout

    def write(self, path, data, root=None):
        target = (root or self.root) / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(data if isinstance(data, str) else yaml.safe_dump(data, allow_unicode=True, sort_keys=False))

    def commit(self, message, cwd=None):
        self.git("add", "-A", cwd=cwd)
        self.git("commit", "-qm", message, cwd=cwd)

    def merged(self, name, change, scenarios=SCENARIOS, decisions=DECISIONS, signed=SIGNED):
        folder = f"spec/changes/{name}"
        self.write(f"{folder}/change.yaml", change)
        self.write(f"{folder}/scenarios.yaml", scenarios)
        self.write(f"{folder}/decisions.yaml", decisions)
        items = {item["id"]: (kind, item) for kind, found in (("scenario", scenarios), ("decision", decisions)) for item in found}
        self.write(f"{folder}/approvals.yaml", [{"id": item_id, "hash": approvals.item_hash(*items[item_id]), "by": "anna", "at": "2026-11-01T10:00", **fields}
                                                for item_id, fields in signed.items() if item_id in items])

    def ids(self, spec, capability, kind="scenario"):
        return [item["id"] for item in spec.get(capability, {}).get(kind, [])]

    def living(self, root):
        spec = effective.read(root / "spec")
        items = {name: {kind: sorted(found[kind], key=lambda item: item["id"]) for kind in archive.KINDS} for name, found in spec.items()}
        return items, effective.capability_files(root / "spec")


class EffectiveSpecTests(EffectiveFixture):

    def test_merged_folder_gives_capability_scenarios_without_archive(self):
        spec = effective.read(self.spec_root)

        self.assertEqual(self.ids(spec, "bar"), ["S-9-1", "S-9-2"])
        self.assertEqual((spec["bar"]["scenario"][0]["since"], spec["bar"]["scenario"][0]["signed"]["by"]), ("KO-9", "anna"))
        self.assertEqual(spec["bar"]["decision"][0]["chosen"], "a")

    def test_own_draft_is_not_in_effective_spec(self):
        self.assertEqual(effective.read(self.spec_root, own="KO-9").keys(), {"orders"})
        self.assertNotIn("S-9-1", effective.items_by_id(self.spec_root / "changes" / "KO-9")["scenario"])

    def test_abandoned_folder_is_not_in_effective_spec(self):
        self.write("spec/changes/KO-9/change.yaml", {"task": "KO-9", "capability": "bar", "abandoned": {"at": "2026-11-06", "by": "kirill", "reason": "закрыта"}})

        self.assertNotIn("bar", effective.read(self.spec_root))

    def test_unsigned_guard_and_rejected_items_of_merged_folder_do_not_act(self):
        self.merged("KO-9", {"task": "KO-9", "capability": "bar"}, signed={**SIGNED, "S-9-1": {"verdict": "approved", "hash": "000000000000"}})

        self.assertEqual(self.ids(effective.read(self.spec_root), "bar"), ["S-9-2"])

    def test_superseded_by_is_computed_from_replaces_and_supersedes_without_touching_files(self):
        before = (self.spec_root / "orders" / "scenarios.yaml").read_text()

        spec = effective.read(self.spec_root)

        self.assertEqual((spec["orders"]["scenario"][0]["superseded_by"], spec["orders"]["decision"][0]["superseded_by"]), ("S-9-2", "D-9-1"))
        self.assertEqual((self.spec_root / "orders" / "scenarios.yaml").read_text(), before)

    def test_merged_folder_without_capability_acts_under_task_name(self):
        self.write("spec/changes/KO-9/change.yaml", {"task": "KO-9"})

        self.assertEqual(self.ids(effective.read(self.spec_root), "ko-9"), ["S-9-1", "S-9-2"])
        self.assertEqual(effective.fallbacks(self.spec_root, own="KO-1"), [("KO-9", "ko-9")])

    def test_amendment_items_act_in_capability_from_change_yaml(self):
        scenarios = [{**SCENARIOS[0], "amendment": "AM-9-1"}, *SCENARIOS[1:]]
        self.merged("KO-9", {"task": "KO-9", "capability": "bar", "amendments": [{"id": "AM-9-1", "capability": "kinoplan"}]}, scenarios=scenarios)

        spec = effective.read(self.spec_root)

        self.assertEqual((self.ids(spec, "bar"), self.ids(spec, "kinoplan")), (["S-9-2"], ["S-9-1"]))

    def test_draft_replacing_scenario_already_replaced_by_merged_task_is_warned(self):
        draft = [{"id": "S-1-1", "title": "Бар продаёт по QR", "given": "QR", "when": "заказ", "then": "ответ 202", "kind": "changed",
                  "risk": "medium", "source": "jira", "replaces": "S-0-1"}]
        self.write("spec/changes/KO-1/change.yaml", {"task": "KO-1", "capability": "bar"})
        self.write("spec/changes/KO-1/scenarios.yaml", draft)

        warnings = validate.check_draft(self.spec_root / "changes" / "KO-1").warnings

        self.assertIn("scenarios.yaml:S-1-1: S-0-1 уже замещён S-9-2: другая задача переписала его раньше, замещай S-9-2 или открой развилку", warnings)


class EffectiveFilesTests(EffectiveFixture):

    def test_rules_of_file_come_from_merged_folder(self):
        self.write("spec/changes/KO-9/files.yaml", "files: [app/Bar.scala]\n")

        with contextlib.redirect_stdout(io.StringIO()) as out:
            files.main(["rules", "app/Bar.scala", "--repo", str(self.root)])

        self.assertEqual(out.getvalue(), "bar:\n  Правила:\n    D-9-1 Права проверяет сервис — a: сервис\n")

    def test_merged_folder_without_files_yaml_owns_files_of_its_commits(self):
        self.assertEqual(effective.capability_files(self.spec_root), {"bar": ["app/Bar.scala"]})

    def test_task_files_yaml_reads_the_same_from_any_checkout(self):
        self.write("spec/changes/KO-9/files.yaml", "files: [app/Bar.scala]\n")
        self.commit("KO-9 | Task files")
        other = self.root.parent / "other"
        self.git("worktree", "add", "-q", "-b", "other", str(other))
        self.write("app/Late.scala", "1", root=other)
        self.commit("later", cwd=other)

        found = [effective.capability_files(root / "spec") for root in (self.root, other)]

        self.assertEqual(found, [{"bar": ["app/Bar.scala"]}, {"bar": ["app/Bar.scala"]}])


class ArchiveInvariantTests(EffectiveFixture):

    def archive(self, root):
        with contextlib.redirect_stdout(io.StringIO()):
            return archive.main(["--spec", str(root / "spec/changes/KO-9")])

    def test_effective_spec_is_the_same_before_and_after_archive(self):
        before = self.living(self.root)

        code = self.archive(self.root)

        self.assertEqual(code, 0)
        self.assertFalse((self.spec_root / "changes" / "KO-9").exists())
        self.assertEqual(self.living(self.root), before)

    def test_two_people_archiving_the_same_merged_task_get_identical_files_that_merge_cleanly(self):
        other = self.root.parent / "other"
        self.git("worktree", "add", "-q", "-b", "bob", str(other))
        self.git("checkout", "-q", "-b", "anna")
        for root, who in ((self.root, "anna"), (other, "bob")):
            self.write(f"app/{who}.scala", "1", root=root)
            self.commit(f"{who} work", cwd=root)
            self.assertEqual(self.archive(root), 0)
            self.commit(f"{who} archives KO-9", cwd=root)

        texts = [{path.relative_to(root).as_posix(): path.read_bytes() for path in sorted((root / "spec").rglob("*.yaml"))} for root in (self.root, other)]
        merge = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "merge", "-q", "--no-edit", "bob"], cwd=self.root, capture_output=True, text=True)

        self.assertEqual(texts[0], texts[1])
        self.assertEqual(merge.returncode, 0, merge.stdout + merge.stderr)


KASSA = [{"id": "S-7-1", "title": "Касса печатает чек", "given": "оплата", "when": "продажа", "then": "чек", "kind": "new", "risk": "medium"}]


class ArchiveMergedTests(EffectiveFixture):

    def kassa(self, signed={"S-7-1": {"verdict": "approved"}}):
        self.merged("KO-7", {"task": "KO-7", "capability": "kassa"}, scenarios=KASSA, decisions=[], signed=signed)
        self.commit("KO-7 | Kassa")

    def run_merged(self, *flags, root=None):
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            code = archive.main(["--merged", "--spec-root", str((root or self.root) / "spec"), *flags])
        self.output, self.errors = out.getvalue(), err.getvalue()
        return code

    def test_merged_compresses_every_merged_task_into_its_capability_and_removes_folders(self):
        self.kassa()

        code = self.run_merged()

        self.assertEqual(code, 0)
        self.assertEqual([item["id"] for item in archive.read_list(self.spec_root / "bar" / "scenarios.yaml")], ["S-9-1", "S-9-2"])
        self.assertEqual([item["id"] for item in archive.read_list(self.spec_root / "kassa" / "scenarios.yaml")], ["S-7-1"])
        self.assertEqual(list((self.spec_root / "changes").iterdir()), [])
        self.assertIn("Сжато 2: KO-7, KO-9; пропущено 0", self.output)

    def test_own_task_not_in_main_branch_is_not_compressed(self):
        self.git("checkout", "-q", "-b", "task")
        self.kassa()

        self.run_merged()

        self.assertTrue((self.spec_root / "changes" / "KO-7").is_dir())
        self.assertFalse((self.spec_root / "kassa").exists())
        self.assertFalse((self.spec_root / "changes" / "KO-9").exists())

    def test_abandoned_merged_task_is_not_compressed(self):
        self.write("spec/changes/KO-9/change.yaml", {"task": "KO-9", "capability": "bar", "abandoned": {"at": "2026-11-06", "by": "kirill", "reason": "закрыта"}})
        self.commit("KO-9 | Abandon")

        code = self.run_merged()

        self.assertEqual(code, 0)
        self.assertTrue((self.spec_root / "changes" / "KO-9").is_dir())
        self.assertFalse((self.spec_root / "bar").exists())
        self.assertIn("Сжато 0; пропущено 0", self.output)

    def test_task_with_debt_is_skipped_and_named_while_others_are_compressed(self):
        self.kassa(signed={})

        code = self.run_merged()

        self.assertEqual(code, 0)
        self.assertTrue((self.spec_root / "changes" / "KO-7").is_dir())
        self.assertFalse((self.spec_root / "changes" / "KO-9").exists())
        self.assertIn("Сжато 1: KO-9; пропущено 1: KO-7 (долг решений: 1)", self.output)

    def test_effective_spec_is_the_same_before_and_after_merged_compression(self):
        self.kassa(signed={})
        before = self.living(self.root)

        self.run_merged()

        self.assertEqual(self.living(self.root), before)

    def test_two_clones_compressing_merged_tasks_get_identical_files_that_merge_cleanly(self):
        self.kassa()
        other = self.root.parent / "other"
        self.git("worktree", "add", "-q", "-b", "bob", str(other))
        self.git("checkout", "-q", "-b", "anna")
        for root, who in ((self.root, "anna"), (other, "bob")):
            self.assertEqual(self.run_merged(root=root), 0)
            self.commit(f"{who} compresses merged tasks", cwd=root)

        texts = [{path.relative_to(root).as_posix(): path.read_bytes() for path in sorted((root / "spec").rglob("*.yaml"))} for root in (self.root, other)]
        merge = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "merge", "-q", "--no-edit", "bob"], cwd=self.root, capture_output=True, text=True)

        self.assertEqual(texts[0], texts[1])
        self.assertEqual(merge.returncode, 0, merge.stdout + merge.stderr)

    def test_merged_together_with_spec_is_an_argument_error(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
            archive.main(["--merged", "--spec", str(self.spec_root / "changes" / "KO-9")])

        self.assertEqual(raised.exception.code, 2)

    def test_merged_outside_git_is_a_plain_error(self):
        outside = self.root.parent / "outside"
        shutil.copytree(self.spec_root, outside / "spec")

        code = self.run_merged(root=outside)

        self.assertEqual(code, 1)
        self.assertIn("не в git-репозитории", self.errors)
        self.assertTrue((outside / "spec" / "changes" / "KO-9").is_dir())


if __name__ == "__main__":
    unittest.main()
