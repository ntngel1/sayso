import contextlib
from datetime import datetime
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import yaml

from sayso import pin_pack, pins, rounds, validate
from sayso.adapters import scalatest

NOW = datetime(2026, 11, 4, 12, 30)
SPEC_FILE = "ok_admin/test/controllers/RefundSpec.scala"

SCALA = '''package controllers

class RefundSpec extends BaseSpec {

  "refund" should {
    "S-1-2 возврат без права отклонён" in {
      val response = call("/refund", role = "guest")
      response.status mustBe 403
    }

    "S-1-1 админ возвращает продажу" in {
      val body = """{"reason": "}"}"""
      val response = call("/refund", body)
      response.status mustBe 200
    }
  }
}
'''

SCENARIOS = '''# Возврат из админки
- id: S-1-1
  title: Админ возвращает продажу
  given: продажа оплачена
  when: админ вызывает возврат
  then: ответ 200
  kind: new
  risk: high
  source: jira
- id: S-1-2
  title: Возврат без права отклонён
  given: админ без права
  when: админ вызывает возврат
  then: ответ 403
  kind: new
  risk: medium
  source: jira
  negative_of: S-1-1
'''

JOURNAL = [
    {"scenario": "S-1-2", "tests": [{"module": "ok-admin", "suite": "controllers.RefundSpec", "name": "S-1-2 возврат без права отклонён"}],
     "red": {"how": "assert", "tail": "200 was not equal to 403"}, "green": True, "commits": ["abc1234"]},
    {"scenario": "S-1-1", "tests": [{"module": "ok-admin", "suite": "controllers.RefundSpec", "name": "S-1-1 админ возвращает продажу"}],
     "red": {"how": "compile", "tail": "not found: value call"}, "green": True, "commits": ["abc1234"],
     "mutation": {"file": "ok_admin/app/Refund.scala", "old": "Ok", "new": "Forbidden", "module": "ok-admin", "tests": ["controllers.RefundSpec"]}},
]


class PinFixture(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.git("init", "-q")
        (self.root / "spec").mkdir()
        (self.root / "spec" / "config.yaml").write_text("test_index: scalatest\n")
        self.write(SPEC_FILE, SCALA)
        self.spec = self.root / "spec" / "changes" / "KO-1"
        self.write("spec/changes/KO-1/change.yaml", "task: KO-1\ncapability: refunds\ngoal: Админ возвращает продажу\nrepos: [online]\n")
        self.write("spec/changes/KO-1/scenarios.yaml", SCENARIOS)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "base")
        self.head = self.git("rev-parse", "HEAD").strip()
        self.journal = self.root / "local" / "journal.yaml"
        self.write_journal(JOURNAL)
        self.pack = self.root / "pack"

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args):
        return subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=self.root,
                              capture_output=True, text=True, check=True).stdout

    def write(self, path, text):
        (self.root / path).parent.mkdir(parents=True, exist_ok=True)
        (self.root / path).write_text(text)

    def write_journal(self, journal):
        self.journal.parent.mkdir(parents=True, exist_ok=True)
        self.journal.write_text(yaml.safe_dump(journal, allow_unicode=True))

    def build_pack(self):
        with contextlib.redirect_stdout(io.StringIO()):
            pin_pack.main(["--spec", str(self.spec), "--journal", str(self.journal), "--repo", str(self.root), "--out", str(self.pack),
                           "--head", self.head, "--title", "Pin KO-1"])
        return {item["id"]: item for item in json.loads((self.pack / "claims.json").read_text())["items"]}

    def approve(self, verdicts):
        rounds.write_json(self.pack / "verdicts.json", verdicts)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            pins.main(["--pack", str(self.pack), "--spec", str(self.spec), "--journal", str(self.journal), "--by", "kirill"])
        return yaml.safe_load((self.spec / "pins.yaml").read_text()), out.getvalue()


class LineKindTests(unittest.TestCase):

    def test_lines_before_first_check_are_setup_and_checks_are_marked(self):
        lines = ['"S-1-1 возврат" in {', "  storedSale(sale)", "  val result = refund(sale.id)", "  result.assertStatus(OK)",
                 "  val rows = audit()", '  rows mustBe Seq("true")', "}"]

        self.assertEqual(pin_pack.line_kinds(lines), ["setup", "setup", "setup", "check", "", "check", ""])

    def test_body_without_checks_has_no_setup(self):
        self.assertEqual(pin_pack.line_kinds(['"S-1-1" in {', "  call()", "}"]), ["", "", ""])


class TestSourceTests(unittest.TestCase):

    def test_body_ends_at_closing_brace_of_its_level_ignoring_braces_in_strings(self):
        lines = SCALA.split("\n")

        body, truncated = scalatest.body_from(lines, 11)

        self.assertEqual(body[-1].strip(), "}")
        self.assertEqual(len(body), 5)
        self.assertFalse(truncated)

    def test_long_body_is_cut_at_limit_and_marked(self):
        lines = ['"S-1-1 x" in {', *["  step()"] * 100, "}"]

        body, truncated = scalatest.body_from(lines, 1)

        self.assertEqual((len(body), truncated), (scalatest.BODY_LIMIT, True))

    def test_body_with_fixture_on_next_line_includes_its_assertions(self):
        lines = ['"проверка" in', "  withFixture(Table(1, 2)) { value =>", "    value mustBe 1", "  }"]

        self.assertEqual(scalatest.source_body(lines, 1), (lines, False))

    def test_body_with_unsupported_continuation_or_interpolation_is_incomplete(self):
        for lines in (['"проверка" in { Future.successful(1) }.map { n => assert(n == 1) }'],
                      ['"проверка" in { Future.successful(1) }', "  .map { n => assert(n == 1) }"],
                      ['"проверка" in { Future.successful(1) }', "  /* пояснение */", "  .map { n => assert(n == 1) }"],
                      ['"проверка" in {', '  val value = s"${"}"}"', "  assert(value.nonEmpty)", "}"]):
            with self.subTest(lines=lines):
                self.assertTrue(scalatest.source_body(lines, 1)[1])


class PinPackTests(PinFixture):

    def test_full_test_body_includes_assertion_after_sixty_lines(self):
        lines = SCALA.splitlines()
        index = next(i for i, line in enumerate(lines) if '"S-1-1 админ возвращает продажу" in {' in line)
        lines[index + 1:index + 1] = ["      setup()"] * 65 + ["      // }"]
        self.write(SPEC_FILE, "\n".join(lines))

        test = self.build_pack()["S-1-1"]["pin"]["tests"][0]

        self.assertFalse(test["truncated"])
        self.assertEqual(test["excerpt"]["lines"][-2][1].strip(), "response.status mustBe 200")

    def test_pin_rejects_an_incomplete_test_body(self):
        self.write(SPEC_FILE, SCALA.replace(
            '"S-1-1 админ возвращает продажу" in {',
            '"S-1-1 админ возвращает продажу" in checkRefund /* fixture */ {'))
        claim = self.build_pack()["S-1-1"]

        self.assertTrue(claim["pin"]["tests"][0]["truncated"])
        self.assertNotIn("body_hash", claim["pin"]["tests"][0])
        entries, output = self.approve({"S-1-1": {"v": "ok"}})

        self.assertEqual(entries, [])
        self.assertIn("полное тело теста не определено", output)

    def test_card_carries_scenario_and_body_of_its_test_from_worktree(self):
        claim = self.build_pack()["S-1-1"]
        test = claim["pin"]["tests"][0]

        self.assertEqual((claim["given"], claim["when"], claim["then"]), ("продажа оплачена", "админ вызывает возврат", "ответ 200"))
        self.assertEqual((test["file"], test["line"], test["end"]), (SPEC_FILE, 11, 15))
        self.assertEqual(test["excerpt"]["lines"][0], [11, '    "S-1-1 админ возвращает продажу" in {', False])
        self.assertEqual(test["body_hash"], pin_pack.body_hash(SCALA.split("\n")[10:15]))
        self.assertEqual(claim["code"], [f"{SPEC_FILE}:11-15"])

    def test_card_keeps_red_run_and_mutation_from_journal(self):
        pin = self.build_pack()["S-1-1"]["pin"]

        self.assertEqual(pin["red"], {"how": "compile", "tail": "not found: value call"})
        self.assertEqual(pin["mutation"]["new"], "Forbidden")
        self.assertEqual(pin["commits"], ["abc1234"])

    def test_test_missing_in_worktree_is_marked_not_found(self):
        self.write_journal([{**JOURNAL[0], "tests": [{**JOURNAL[0]["tests"][0], "name": "S-1-2 нет такого"}]}])

        test = self.build_pack()["S-1-2"]["pin"]["tests"][0]

        self.assertEqual((test["found"], test.get("body_hash")), (False, None))

    def test_pin_pack_passes_validation_without_diff(self):
        self.build_pack()

        report = validate.validate(self.root, self.pack, "HEAD", self.head)

        self.assertEqual((report.errors, report.warnings), ([], []))

    def test_page_builds_in_pin_mode_with_high_scenario_first_and_test_body_as_code(self):
        self.build_pack()
        out = self.pack / "page.html"

        subprocess.run([sys.executable, "-m", "sayso.page", "--inputs", str(self.pack), "--head", self.head, "--title", "Pin",
                        "--out", str(out)], cwd=self.root, capture_output=True, text=True, check=True)

        data = json.loads((out.parent / "data.json").read_text())
        self.assertTrue(data["pin"])
        self.assertEqual([item["id"] for item in data["items"]], ["S-1-1", "S-1-2"])
        self.assertEqual(data["items"][0]["excerpts"][0]["focus"], [11, 11])
        self.assertEqual(data["items"][0]["excerpts"][0]["kinds"], ["setup", "setup", "setup", "check", ""])
        self.assertTrue(json.loads((self.pack / "pack.json").read_text())["pin"])


class PinApproveTests(PinFixture):

    def setUp(self):
        super().setUp()
        self.claims = self.build_pack()

    def test_owner_verdicts_become_test_signatures_with_body_hash(self):
        signed, _ = self.approve({"S-1-1": {"v": "ok", "choice": "ok"}, "S-1-2": {"v": "bad", "choice": "bad", "note": "проверяет 401, а не 403"}})

        self.assertEqual([(entry["scenario"], entry["verdict"], entry.get("note")) for entry in signed],
                         [("S-1-2", "rejected", "проверяет 401, а не 403"), ("S-1-1", "approved", None)])
        self.assertEqual(signed[1]["test"], {"module": "ok-admin", "suite": "controllers.RefundSpec", "name": "S-1-1 админ возвращает продажу"})
        self.assertEqual(signed[1]["body_hash"], self.claims["S-1-1"]["pin"]["tests"][0]["body_hash"])

    def test_rejection_without_comment_and_question_are_not_signed(self):
        signed, out = self.approve({"S-1-1": {"v": "ask", "choice": "ask", "note": "почему 200?"}, "S-1-2": {"v": "bad", "choice": "bad"}})

        self.assertEqual(signed, [])
        self.assertIn("S-1-2: «не про это» без комментария", out)
        self.assertIn("High без подписи (1): S-1-1", out)

    def test_journal_changed_after_pack_is_not_signed(self):
        self.write_journal([JOURNAL[0], {**JOURNAL[1], "tests": [JOURNAL[0]["tests"][0]]}])

        signed, out = self.approve({"S-1-1": {"v": "ok", "choice": "ok"}})

        self.assertEqual(signed, [])
        self.assertIn("S-1-1: тесты в журнале изменились после сборки пакета", out)

    def test_rerun_rewrites_file_and_keeps_time_of_unchanged_signatures(self):
        verdicts = {"S-1-1": {"v": "ok", "choice": "ok"}}
        rounds.write_json(self.pack / "verdicts.json", verdicts)
        args = ["--pack", str(self.pack), "--spec", str(self.spec), "--journal", str(self.journal), "--by", "kirill"]
        first, _ = pins.build(self.pack, pins.approvals.load_draft(self.spec), JOURNAL, "kirill", now=NOW)
        (self.spec / "pins.yaml").write_text(yaml.safe_dump(first, allow_unicode=True, sort_keys=False))

        with contextlib.redirect_stdout(io.StringIO()):
            pins.main(args)
            pins.main(args)

        self.assertEqual(yaml.safe_load((self.spec / "pins.yaml").read_text()), first)


class PinCheckTests(PinFixture):

    def setUp(self):
        super().setUp()
        self.build_pack()

    def warnings(self):
        return validate.validate(self.root, self.pack, "HEAD", self.head).warnings

    def test_high_scenario_without_signature_is_a_warning_once_pins_exist(self):
        (self.spec / "pins.yaml").write_text("[]\n")

        self.assertEqual(self.warnings(), ["claims.json:S-1-1: нет подписи «тест про это» в pins.yaml для controllers.RefundSpec «S-1-1 админ возвращает продажу»"])

    def test_signature_of_old_test_body_is_an_error_until_marked_stale(self):
        self.approve({"S-1-1": {"v": "ok", "choice": "ok"}})
        self.write(SPEC_FILE, SCALA.replace("mustBe 200", "mustBe 201"))
        self.git("commit", "-qam", "change test")
        self.head = self.git("rev-parse", "HEAD").strip()
        self.build_pack()
        named = "controllers.RefundSpec «S-1-1 админ возвращает продажу»"

        self.assertEqual(validate.validate(self.root, self.pack, "HEAD", self.head).errors,
                         [f"claims.json:S-1-1: тело {named} изменилось после подписи, а подпись не помечена stale: запусти sayso approve"])

        pinned = yaml.safe_load((self.spec / "pins.yaml").read_text())
        (self.spec / "pins.yaml").write_text(yaml.safe_dump([{**entry, "stale": True} for entry in pinned], allow_unicode=True))

        self.assertEqual(self.warnings(), [f"claims.json:S-1-1: тело {named} изменилось после подписи, подпись устарела"])

    def test_signed_high_scenario_passes(self):
        self.approve({"S-1-1": {"v": "ok", "choice": "ok"}})

        self.assertEqual(self.warnings(), [])


if __name__ == "__main__":
    unittest.main()
