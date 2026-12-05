from pathlib import Path
import re
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from sayso import adapters, approvals, freshness, test_coverage


def git(root, *args):
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True).stdout.strip()


def write(root, name, text):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def commit(root):
    git(root, "add", ".")
    git(root, "commit", "-qm", "fixture")
    return git(root, "rev-parse", "HEAD")


def ref(name, **fields):
    return {"module": "sales", "suite": "RefundSpec", "name": name, **fields}


def scenario(number, name, **fields):
    return {"id": f"S-1-{number}", "tests": [ref(name)], **fields}


def scala(*names):
    tests = "\n".join(f'  "{name}" in {{\n    amount mustBe {amount}\n  }}' for name, amount in names)
    return f"class RefundSpec {{\n{tests}\n}}\n"


class TestCoverage(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = "sales/test/RefundSpec.scala"

    def repo(self, name):
        root = self.root / name
        root.mkdir()
        git(root, "init", "-qb", "main")
        git(root, "config", "user.email", "test@example.com")
        git(root, "config", "user.name", "Test")
        return root

    def draft(self, base, scenarios=(), decisions=(), repos=("app",)):
        return {"change": {"base": base, "repos": list(repos)}, "scenario": list(scenarios), "decision": list(decisions)}

    def snapshot(self, root, revision=None):
        return freshness.repository(root, revision, adapters.load("scalatest").TEST_PATH)

    def test_compares_test_bodies_and_counts_only_explicit_links(self):
        root = self.repo("app")
        write(root, self.path, scala(("старый", 100), ("изменённый", 100)))
        base = commit(root)
        write(root, self.path, scala(("старый", 100), ("изменённый", 200), ("без ID, но со ссылкой", 300), ("S-1-2 только в имени", 400)))
        draft = self.draft(base, [scenario(1, "без ID, но со ссылкой"), scenario(2, "другой тест")])

        found = test_coverage.build(draft, [], {}, {"primary": self.snapshot(root)}, "scalatest")

        self.assertEqual(found["counts"], {"new": 2, "changed": 1, "linked": 1, "unlinked": 2})
        self.assertEqual([(row["name"], row["kind"]) for row in found["items"]],
                         [("изменённый", "changed"), ("S-1-2 только в имени", "new")])

    def test_only_applicable_scenarios_and_active_journal_entries_count(self):
        root = self.repo("app")
        write(root, self.path, scala())
        base = commit(root)
        write(root, self.path, scala(("невыбранный", 100), ("ожидающий выбора", 200), ("снятый", 300),
                                     ("отклонённый", 400), ("в журнале", 500), ("в действующей спеке", 600)))
        decision = {"id": "D-1-1", "title": "Режим"}
        rejected = scenario(4, "отклонённый")
        draft = self.draft(base, [scenario(1, "невыбранный", requires={"decision": "D-1-1", "option": "b"}),
                                  scenario(2, "ожидающий выбора", requires={"decision": "D-1-2", "option": "a"}),
                                  scenario(3, "снятый", retired={"by": "owner", "note": "устарел"}), rejected,
                                  {"id": "S-1-5"}], [decision])
        draft["capability_scenarios"] = {"S-2-1": {"id": "S-2-1", "tests": [ref("в действующей спеке", repo="app")]}}
        signed = {"D-1-1": {"hash": approvals.item_hash("decision", decision), "chosen": "a"},
                  "S-1-4": {"hash": approvals.item_hash("scenario", rejected), "verdict": "rejected"}}
        journal = [{"scenario": "S-1-5", "tests": [ref("в журнале")]},
                   {"scenario": "S-1-1", "tests": [ref("невыбранный")]}]

        found = test_coverage.build(draft, journal, signed, {"primary": self.snapshot(root)}, "scalatest")

        self.assertEqual(found["counts"], {"new": 6, "changed": 0, "linked": 2, "unlinked": 4})
        self.assertEqual([row["name"] for row in found["items"]], ["невыбранный", "ожидающий выбора", "снятый", "отклонённый"])
        self.assertEqual([row["name"] for row in found["journal_only"]], ["в журнале"])

    def test_pinned_repository_uses_its_base_and_adapter(self):
        root = self.repo("app")
        write(root, self.path, scala())
        base = commit(root)
        write(root, self.path, scala(("полностью возвращать", 100)))

        extra = self.repo("other")
        write(extra, "spec/config.yaml", "test_index: fixture\n")
        write(extra, "test with spaces/refunds.probe", "полностью возвращать=100\n")
        extra_base = commit(extra)
        git(extra, "switch", "-qc", "feature")
        write(extra, "test with spaces/refunds.probe", "полностью возвращать=200\nчастично возвращать=300\n")
        extra_revision = commit(extra)
        write(extra, "test with spaces/refunds.probe", "позднее изменение=400\n")
        write(extra, "spec/config.yaml", "test_index: scalatest\n")
        commit(extra)

        def bodies(text):
            return {line.split("=", 1)[0]: {"line": number, "lines": [line]} for number, line in enumerate(text.splitlines(), 1)}

        def source(path, module, suite, name, revision=None):
            self.assertEqual((path, module, suite, revision), (extra.resolve(), "sales", "RefundSpec", extra_revision))
            file = "test with spaces/refunds.probe"
            return {"file": file, **bodies(git(path, "show", f"{revision}:{file}"))[name]}

        actual = adapters.load
        alternate = SimpleNamespace(TEST_PATH=re.compile(r"\.probe$"), test_bodies=bodies, test_source=source)
        drafts = self.draft(base, [{"id": "S-1-1", "tests": [ref("полностью возвращать", repo="other", module="other/sales")]}])

        with mock.patch.object(adapters, "load", side_effect=lambda name: alternate if name == "fixture" else actual(name)):
            found = test_coverage.build(drafts, [], {}, {"primary": self.snapshot(root), "other": self.snapshot(extra, extra_revision)}, "scalatest")

        self.assertEqual(found["repositories"]["other"]["base"], extra_base)
        self.assertEqual(found["repositories"]["other"]["adapter"], "fixture")
        self.assertEqual(found["counts"], {"new": 2, "changed": 1, "linked": 1, "unlinked": 2})
        self.assertEqual([(row["repo"], row["name"]) for row in found["items"]],
                         [("other", "частично возвращать"), ("primary", "полностью возвращать")])

    def test_renamed_file_keeps_old_test_and_untracked_file_is_examined(self):
        root = self.repo("app")
        write(root, self.path, scala(("перенесённый", 100)))
        base = commit(root)
        moved = "another sales/test/RefundSpec.scala"
        (root / moved).parent.mkdir(parents=True)
        git(root, "mv", self.path, moved)
        write(root, "another sales/test/UntrackedSpec.scala", scala(("новый", 200)))

        report = test_coverage.build(self.draft(base), [], {}, {"primary": self.snapshot(root)}, "scalatest")

        self.assertEqual([(row["file"], row["name"]) for row in report["items"]], [("another sales/test/UntrackedSpec.scala", "новый")])

    def test_missing_base_is_an_advisory_error(self):
        root = self.repo("app")
        write(root, self.path, scala())
        commit(root)

        report = test_coverage.build(self.draft("missing"), [], {}, {"primary": self.snapshot(root)}, "scalatest")

        self.assertIn("missing", report["repositories"]["primary"]["error"])
        self.assertIn("Репозиториев без результата: 1", test_coverage.summary(report, "report.json"))
        self.assertNotIn("без привязки к применимому сценарию 0", test_coverage.summary(report, "report.json"))

    def test_missing_declared_repository_leaves_partial_coverage(self):
        root = self.repo("app")
        write(root, self.path, scala())
        base = commit(root)
        write(root, self.path, scala(("возврат", 100)))

        report = test_coverage.build(self.draft(base, repos=("app", "other")), [], {}, {"primary": self.snapshot(root)}, "scalatest")

        self.assertFalse(report["complete"])
        self.assertIn("--repo-extra other=", report["repositories"]["other"]["error"])
        self.assertEqual(report["counts"]["unlinked"], 1)

    def test_explicit_pin_at_current_head_does_not_inspect_dirty_extra_repository(self):
        root = self.repo("app")
        write(root, self.path, scala())
        base = commit(root)
        extra = self.repo("other")
        write(extra, self.path, scala())
        pinned = commit(extra)
        write(extra, self.path, scala(("только в worktree", 100)))
        extra_snapshot = freshness.repository(extra, pinned, adapters.load("scalatest").TEST_PATH, pinned=True)

        report = test_coverage.build(self.draft(base), [], {}, {"primary": self.snapshot(root), "other": extra_snapshot}, "scalatest")

        self.assertFalse(report["repositories"]["other"]["worktree"])
        self.assertEqual(report["items"], [])

    def test_unrecognized_tests_and_partial_bodies_are_reported(self):
        root = self.repo("app")
        write(root, self.path, scala())
        base = commit(root)
        write(root, self.path, 'class RefundSpec {\n  "сложное тело" in check(first)(second)\n}\n')
        write(root, "sales/test/another_language.py", "def test_refund(): pass\n")

        report = test_coverage.build(self.draft(base), [], {}, {"primary": self.snapshot(root)}, "scalatest")

        self.assertEqual(report["repositories"]["primary"]["unindexed_files"], ["sales/test/another_language.py"])
        self.assertEqual([row["name"] for row in report["repositories"]["primary"]["incomplete_bodies"]], ["сложное тело"])
        self.assertEqual(report["counts"]["new"], 1)
