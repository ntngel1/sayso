import contextlib
import io
import json

import yaml

from sayso import approvals, rebuild, rounds, validate
from test_pin import JOURNAL, PinFixture


class JournalCheckTests(PinFixture):

    def scenarios(self, **fields):
        items = yaml.safe_load((self.spec / "scenarios.yaml").read_text())
        (self.spec / "scenarios.yaml").write_text(yaml.safe_dump([{**item, **fields.get(item["id"], {})} for item in items],
                                                                 allow_unicode=True, sort_keys=False))

    def sign(self, scenario_id, verdict="approved"):
        item = next(item for item in approvals.load_draft(self.spec)["scenario"] if item["id"] == scenario_id)
        (self.spec / "approvals.yaml").write_text(yaml.safe_dump([{"id": scenario_id, "hash": approvals.item_hash("scenario", item),
                                                                   "verdict": verdict, "by": "anna", "at": "2026-11-01T10:00"}], allow_unicode=True))

    def check(self):
        return validate.check_journal(self.spec, self.journal, validate.test_locator(self.root))

    def test_journal_matching_worktree_and_spec_has_no_errors(self):
        self.scenarios(**{"S-1-1": {"tests": [JOURNAL[1]["tests"][0]]}})
        self.sign("S-1-1")

        self.assertEqual(self.check(), [])

    def test_renamed_test_in_journal_is_not_found_in_worktree(self):
        renamed = {**JOURNAL[1], "tests": [{**JOURNAL[1]["tests"][0], "name": "S-1-1 старое имя"}]}
        self.write_journal([JOURNAL[0], renamed])

        self.assertEqual(self.check(), [{"where": "journal.yaml:S-1-1",
                                         "message": "тест «controllers.RefundSpec S-1-1 старое имя» не найден в worktree"}])

    def test_scenario_with_tests_but_without_journal_record_is_an_error(self):
        self.write_journal([JOURNAL[1]])
        self.scenarios(**{"S-1-2": {"tests": [JOURNAL[0]["tests"][0]]}})

        self.assertEqual(self.check(), [{"where": "journal.yaml:S-1-2", "message": "нет записи в журнале, карточку теста не собрать"}])

    def test_signed_high_without_tests_and_record_is_an_error_unsigned_is_not(self):
        self.write_journal([JOURNAL[0]])
        unsigned = self.check()
        self.sign("S-1-1")

        self.assertEqual((unsigned, self.check()),
                         ([], [{"where": "journal.yaml:S-1-1", "message": "нет записи в журнале, карточку теста не собрать"}]))

    def test_missing_journal_is_one_error(self):
        self.journal.unlink()

        self.assertEqual(self.check(), [{"where": "journal.yaml", "message": "файла нет"}])

    def pack_with_round(self):
        self.pack.mkdir()
        (self.pack / "pack.yaml").write_text(yaml.safe_dump({"spec": str(self.spec), "journal": str(self.journal), "repo": str(self.root)}))
        rounds.create_round(self.pack, [{"id": "task:1"}], "abc", kind="question")
        rounds.write_json(rounds.rounds_dir(self.pack) / "1-response.json", {"round": 1, "items": [{"id": "task:1", "status": "answered", "text": "Да"}]})

    def test_rounds_check_prints_journal_errors_and_fails(self):
        self.write_journal([JOURNAL[1]])
        self.scenarios(**{"S-1-2": {"tests": [JOURNAL[0]["tests"][0]]}})
        self.pack_with_round()

        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = rounds.main(["check", "--inputs", str(self.pack), "--round", "1"])

        self.assertEqual(code, 1)
        self.assertIn("журнал: journal.yaml:S-1-2: нет записи в журнале, карточку теста не собрать", out.getvalue().splitlines())

    def test_draft_check_of_rebuild_records_journal_errors(self):
        self.write_journal([JOURNAL[1]])
        self.scenarios(**{"S-1-2": {"tests": [JOURNAL[0]["tests"][0]]}})
        self.pack.mkdir()

        rebuild.draft_check(self.pack, {"spec": str(self.spec), "journal": str(self.journal), "repo": str(self.root)}, "abc")

        self.assertIn({"where": "journal.yaml:S-1-2", "message": "нет записи в журнале, карточку теста не собрать"},
                      json.loads((self.pack / "draft-check.json").read_text())["errors"])

    def test_broken_locator_becomes_one_error_instead_of_crash(self):
        errors = validate.pack_journal_errors({"spec": str(self.spec), "journal": str(self.journal), "repo": str(self.root),
                                               "config": str(self.root / "нет.yaml")})

        self.assertEqual([error["where"] for error in errors], ["journal.yaml"])
        self.assertIn("проверка журнала упала", errors[0]["message"])
