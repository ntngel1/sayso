import contextlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

from sayso import weakening

SPEC = "app/test/RefundSpec.scala"
BASE = '''class RefundSpec extends BaseSpec {
  "Возврат" should {
    "S-1 отдаёт 200" in {
      status shouldBe 200
    }
    "S-2 отказ без права" in {
      status shouldBe 403
    }
    "S-3 повтор" in {
      repeat shouldBe Conflict
    }
    "S-4 ждёт развилку" in pending
  }
}
'''


class Fixture(unittest.TestCase):

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.git("init", "-q")
        self.write("spec/config.yaml", "test_index: scalatest\n")
        self.write(SPEC, BASE)
        self.write("app/Refund.scala", "object Refund\n")
        self.base = self.commit()

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.root), *args], capture_output=True, text=True, check=True).stdout

    def write(self, path, text):
        (self.root / path).parent.mkdir(parents=True, exist_ok=True)
        (self.root / path).write_text(text)

    def commit(self):
        self.git("add", "-A")
        self.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "next")
        return self.git("rev-parse", "HEAD").strip()

    def run_weakening(self, *flags):
        with contextlib.chdir(self.root), contextlib.redirect_stdout(io.StringIO()) as out:
            code = weakening.main(["--base", self.base, *flags])
        self.assertEqual(code, 0)
        return out.getvalue()

    def result(self, *flags):
        return {item["file"]: item for item in json.loads(self.run_weakening("--json", *flags))["items"]}

    def findings(self, *flags):
        """Находки без ключа: ключ проверяется отдельно."""
        return {path: {**item, "findings": [{key: value for key, value in finding.items() if key != "key"} for finding in item["findings"]]}
                for path, item in self.result(*flags).items()}


class WeakeningTests(Fixture):

    def test_removed_test_file_is_reported_as_removed_file_only(self):
        self.write("app/test/OtherSpec.scala", '"x" should {\n  "y" in {\n    a shouldBe 1\n  }\n}\n')
        self.base = self.commit()
        (self.root / "app/test/OtherSpec.scala").unlink()
        self.commit()

        self.assertEqual(self.findings()["app/test/OtherSpec.scala"]["findings"], [{"kind": "removed-file"}])

    def test_test_gone_from_head_is_reported_by_full_name_without_its_own_asserts(self):
        self.write(SPEC, BASE.replace('    "S-3 повтор" in {\n      repeat shouldBe Conflict\n    }\n', "")
                   .replace("      status shouldBe 403\n", ""))
        self.commit()

        self.assertEqual(self.findings()[SPEC]["findings"], [
            {"kind": "removed-test", "name": "Возврат / S-3 повтор"},
            {"kind": "removed-assert", "line": 7, "text": "status shouldBe 403"}])

    def test_test_turned_ignored_or_pending_is_disabled_and_already_pending_one_is_not(self):
        self.write(SPEC, BASE.replace('"S-1 отдаёт 200" in {', '"S-1 отдаёт 200" ignore {')
                   .replace("      status shouldBe 403\n", "      pending\n      status shouldBe 403\n"))
        self.commit()

        self.assertEqual(self.findings()[SPEC]["findings"], [
            {"kind": "disabled", "name": "Возврат / S-1 отдаёт 200", "line": 3},
            {"kind": "disabled", "name": "Возврат / S-2 отказ без права", "line": 6}])

    def test_removed_asserts_are_capped_at_five_per_file_and_moved_ones_are_not_counted(self):
        asserts = "".join(f"      field{n} shouldBe {n}\n" for n in range(7))
        self.write(SPEC, BASE.replace("      status shouldBe 200\n", "      status shouldBe 200\n" + asserts))
        self.base = self.commit()
        self.write(SPEC, BASE.replace("      status shouldBe 200\n", "").replace("      repeat shouldBe Conflict\n",
                                                                          "      repeat shouldBe Conflict\n      status shouldBe 200\n"))
        self.commit()

        item = self.findings()[SPEC]
        self.assertEqual([finding["text"] for finding in item["findings"]], [f"field{n} shouldBe {n}" for n in range(5)])
        self.assertEqual(item["more"], 2)
        self.assertIn("и ещё удалённых ассертов: 2", self.run_weakening())

    def test_value_named_pending_or_a_pending_call_does_not_disable_a_test(self):
        self.write(SPEC, BASE.replace("      status shouldBe 200\n", "      val pending = order.pending(1)\n      Right(pending) shouldBe status\n      status shouldBe 200\n"))
        self.commit()

        self.assertEqual(self.findings(), {})

    def test_added_tests_and_code_changes_mean_no_weakening(self):
        self.write(SPEC, BASE.replace('    "S-4', '    "S-5 новый" in {\n      ok shouldBe true\n    }\n    "S-4'))
        self.write("app/Refund.scala", "object Refund { val x = 1 }\n")
        self.commit()

        self.assertEqual(self.run_weakening(), "Ослаблений нет\n")

    def test_json_goes_to_stdout_and_out_file_alike_with_head_and_base(self):
        self.write(SPEC, BASE.replace("      status shouldBe 403\n", ""))
        head = self.commit()
        out = self.root / "local/weakening.json"

        printed = json.loads(self.run_weakening("--json", "--out", str(out)))
        text = self.run_weakening()

        self.assertEqual(printed, json.loads(out.read_text()))
        self.assertEqual((printed["head"], printed["base"]), (head, self.base))
        self.assertEqual(text, f"{SPEC}\n  удалён ассерт, строка 7: status shouldBe 403\nОткрытых находок без вердикта судьи: 1\n")

    def test_renamed_test_with_the_same_body_is_explained_and_its_asserts_are_not_reported(self):
        self.write(SPEC, BASE.replace('"S-3 повтор" in {', '"S-3 S-9-1 повтор" in {').replace("      repeat shouldBe Conflict\n", "\n      repeat   shouldBe Conflict\n"))
        self.commit()

        self.assertEqual(self.findings()[SPEC]["findings"], [
            {"kind": "removed-test", "name": "Возврат / S-3 повтор", "explained": {
                "by": "renamed", "why": "переименован в «Возврат / S-3 S-9-1 повтор»", "to": {"file": SPEC, "name": "Возврат / S-3 S-9-1 повтор"}}}])
        self.assertEqual(self.run_weakening(), "Объяснено автоматически находок: 1 (переименование 1)\n")

    def test_one_new_test_explains_only_one_of_two_removed_tests_with_the_same_body(self):
        twin = BASE.replace('"S-3 повтор" in {', '"S-5 дубль" in {\n      repeat shouldBe Conflict\n    }\n    "S-3 повтор" in {')
        self.write(SPEC, twin)
        self.base = self.commit()
        self.write(SPEC, BASE.replace('"S-3 повтор" in {', '"S-6 один" in {'))
        self.commit()

        findings = self.findings()[SPEC]["findings"]

        self.assertEqual([bool(finding.get("explained")) for finding in findings], [True, False])

    def test_test_with_a_similar_name_but_another_body_stays_open(self):
        self.write(SPEC, BASE.replace('"S-3 повтор" in {\n      repeat shouldBe Conflict', '"S-3 не повтор" in {\n      repeat shouldBe Ok'))
        self.commit()

        findings = self.findings()[SPEC]["findings"]

        self.assertEqual([(finding["kind"], finding.get("explained")) for finding in findings], [("removed-test", None)])

    def test_test_moved_to_another_file_is_explained_and_a_removed_file_of_moved_tests_too(self):
        self.write("app/test/OtherSpec.scala", '"x" should {\n  "y" in {\n    a shouldBe 1\n  }\n}\n')
        self.base = self.commit()
        (self.root / "app/test/OtherSpec.scala").unlink()
        self.write(SPEC, BASE.replace('    "S-3 повтор" in {\n      repeat shouldBe Conflict\n    }\n', ""))
        self.write("app/test/NewSpec.scala", '"Новый" should {\n  "y" in {\n    a shouldBe 1\n  }\n  "S-3 повтор" in {\n    repeat shouldBe Conflict\n  }\n}\n')
        self.commit()

        found = self.findings()

        self.assertEqual(found[SPEC]["findings"][0]["explained"]["why"], "перенесён в app/test/NewSpec.scala: «Новый / S-3 повтор»")
        self.assertEqual(found["app/test/OtherSpec.scala"]["findings"], [
            {"kind": "removed-file", "explained": {"by": "moved", "why": "все тесты (1) перенесены: app/test/NewSpec.scala"}}])

    def test_removed_file_with_some_tests_moved_names_the_lost_ones(self):
        self.write("app/test/OtherSpec.scala", '"x" should {\n  "y" in {\n    a shouldBe 1\n  }\n  "z" in {\n    b shouldBe 2\n  }\n}\n')
        self.base = self.commit()
        (self.root / "app/test/OtherSpec.scala").unlink()
        self.write("app/test/NewSpec.scala", '"Новый" should {\n  "y" in {\n    a shouldBe 1\n  }\n}\n')
        self.commit()

        self.assertEqual(self.findings()["app/test/OtherSpec.scala"]["findings"], [{"kind": "removed-file", "missing": ["x / z"]}])

    def test_key_depends_on_file_kind_and_name_not_on_line(self):
        self.write(SPEC, BASE.replace('    "S-3 повтор" in {\n      repeat shouldBe Conflict\n    }\n', ""))
        self.commit()
        first = self.result()[SPEC]["findings"][0]["key"]
        self.write(SPEC, "// сдвиг\n" + BASE.replace('    "S-3 повтор" in {\n      repeat shouldBe Conflict\n    }\n', ""))
        self.commit()

        self.assertEqual(self.result()[SPEC]["findings"][0]["key"], first)

    def test_old_weakening_file_without_keys_and_explanations_is_all_open(self):
        path = self.root / "old.json"
        path.write_text(json.dumps({"items": [{"file": SPEC, "findings": [{"kind": "removed-test", "name": "A"}], "more": 1}]}))

        items = weakening.load(path)

        self.assertEqual((weakening.is_open(items[0]), weakening.item_lines(items[0]), weakening.explained_block(items)),
                         (True, ["удалён тест «A»", "и ещё удалённых ассертов: 1"], []))


SCENARIOS = [
    {"id": "S-2-1", "title": "a", "kind": "changed", "replaces": "S-1-1", "risk": "medium"},
    {"id": "S-2-2", "title": "b", "kind": "new", "risk": "medium", "retired": {"by": "D-2-1", "moved_to": []}},
    {"id": "S-2-3", "title": "c", "kind": "new", "risk": "high"},
    {"id": "S-2-4", "title": "d", "kind": "new", "risk": "medium"}]
SPEC_BASE = BASE.replace("S-1 ", "S-1-1 ").replace("S-2 ", "S-2-2 ").replace("S-3 ", "S-2-3 ").replace("S-4 ", "S-2-4 ")


class ExplainedWeakeningTests(Fixture):
    """Спека задачи и судья поверх механического слоя."""

    def setUp(self):
        super().setUp()
        self.write("spec/changes/T-2/scenarios.yaml", yaml.safe_dump(SCENARIOS, allow_unicode=True))
        self.write(SPEC, SPEC_BASE)
        self.base = self.commit()

    def judge(self, verdicts, head=None):
        path = self.root / "local/weakening-judge.yaml"
        self.write("local/weakening-judge.yaml", yaml.safe_dump({"head": head or self.git("rev-parse", "HEAD").strip(), "verdicts": verdicts},
                                                                allow_unicode=True))
        return str(path)

    def drop(self, name):
        start = SPEC_BASE.index(f'    "{name}')
        line_end = SPEC_BASE.index("\n", start) + 1
        end = SPEC_BASE.index("    }\n", start) + 6 if "{" in SPEC_BASE[start:line_end] else line_end
        return SPEC_BASE[:start] + SPEC_BASE[end:]

    def gone(self, *flags):
        return self.findings("--spec", "spec/changes/T-2", *flags)[SPEC]["findings"][0]

    def key_of(self):
        return self.result()[SPEC]["findings"][0]["key"]

    def test_tests_of_replaced_or_retired_scenarios_are_explained_by_the_task_spec(self):
        self.write(SPEC, self.drop("S-1-1").replace('"S-2-2 отказ без права" in {', '"S-2-2 отказ без права" ignore {'))
        self.commit()

        found = self.findings("--spec", "spec/changes/T-2")[SPEC]["findings"]

        self.assertEqual([finding["explained"] for finding in found], [{"by": "spec", "why": "S-1-1 заменён S-2-1"},
                                                                       {"by": "spec", "why": "S-2-2 снят (D-2-1)"}])

    def test_test_with_one_living_scenario_id_is_not_explained_by_the_spec(self):
        self.write(SPEC, SPEC_BASE.replace('"S-1-1 отдаёт 200" in {', '"S-1-1 S-2-4 отдаёт 200" in {\n      x shouldBe 1'))
        self.base = self.commit()
        self.write(SPEC, SPEC_BASE)
        self.commit()

        self.assertNotIn("explained", self.gone())

    def test_judge_covered_by_a_living_test_closes_the_finding(self):
        self.write(SPEC, self.drop("S-2-4").replace("      status shouldBe 200\n", "      status shouldBe 200\n      waits shouldBe true\n"))
        self.commit()

        finding = self.gone("--judge", self.judge([{"key": self.key_of(), "verdict": "covered", "by": {"file": SPEC, "name": "S-1-1 отдаёт 200"},
                                                    "why": "ассерт waits shouldBe true"}]))

        self.assertEqual(finding["explained"]["why"], f"судья: защищает «S-1-1 отдаёт 200» ({SPEC}) — ассерт waits shouldBe true")

    def test_judge_naming_a_missing_or_disabled_test_leaves_the_finding_open_with_its_note(self):
        self.write(SPEC, self.drop("S-2-4"))
        self.commit()
        verdict = {"key": self.key_of(), "verdict": "covered", "by": {"file": SPEC, "name": "S-9-9 нет такого"}, "why": "так"}

        finding = self.gone("--judge", self.judge([verdict]))

        self.assertNotIn("explained", finding)
        self.assertEqual(finding["judge"], {"verdict": "covered", "why": "так", "refused": f"теста «S-9-9 нет такого» нет в {SPEC}"})
        self.assertIn("— судья: покрыто: так (не принято: теста «S-9-9 нет такого» нет в", self.run_weakening("--judge", self.judge([verdict])))

    def test_judge_verdict_given_before_the_file_changed_is_stale(self):
        self.write(SPEC, self.drop("S-2-4"))
        judged = self.commit()
        self.write(SPEC, self.drop("S-2-4") + "// правка\n")
        self.commit()
        verdict = {"key": self.key_of(), "verdict": "covered", "by": {"file": SPEC, "name": "S-1-1 отдаёт 200"}, "why": "так"}

        finding = self.gone("--judge", self.judge([verdict], head=judged))

        self.assertEqual(finding["judge"]["refused"], "устарел: файлы менялись после судьи")

    def test_judge_lost_keeps_the_finding_open_with_its_why(self):
        self.write(SPEC, self.drop("S-2-4"))
        self.commit()

        finding = self.gone("--judge", self.judge([{"key": self.key_of(), "verdict": "lost", "why": "ассерта больше нет"}]))

        self.assertEqual((finding.get("explained"), finding["judge"]), (None, {"verdict": "lost", "why": "ассерта больше нет"}))

    def test_judge_retired_by_a_task_item_closes_and_an_unknown_item_does_not(self):
        self.write(SPEC, self.drop("S-2-4"))
        self.commit()
        key = self.key_of()

        closed = self.gone("--judge", self.judge([{"key": key, "verdict": "retired", "item": "S-2-2", "why": "развилка отменила"}]))
        refused = self.gone("--judge", self.judge([{"key": key, "verdict": "retired", "item": "D-7-1", "why": "развилка отменила"}]))

        self.assertEqual(closed["explained"]["why"], "судья: снято пунктом S-2-2 — развилка отменила")
        self.assertEqual(refused["judge"]["refused"], "D-7-1 — не пункт спеки задачи и не снятый ею")

    def test_judge_retired_closes_a_high_scenario_test_only_by_an_item_that_names_its_id(self):
        scenarios = [*SCENARIOS, {"id": "S-2-5", "title": "вместо S-2-3 теперь 200", "kind": "changed", "risk": "medium"}]
        self.write("spec/changes/T-2/scenarios.yaml", yaml.safe_dump(scenarios, allow_unicode=True))
        self.write(SPEC, self.drop("S-2-3"))
        self.commit()
        key = self.key_of()

        named = self.gone("--judge", self.judge([{"key": key, "verdict": "retired", "item": "S-2-5", "why": "ответ сменился"}]))
        silent = self.gone("--judge", self.judge([{"key": key, "verdict": "retired", "item": "S-2-4", "why": "ответ сменился"}]))

        self.assertEqual(named["explained"]["item"], "S-2-5")
        self.assertIn("сценарий high S-2-3", silent["judge"]["refused"])

    def test_judge_does_not_close_a_high_scenario_test_unless_the_replacement_carries_its_id(self):
        self.write(SPEC, self.drop("S-2-3").replace('    "S-2-4', '    "S-2-3 новый повтор" in {\n      repeat mustBe Conflict\n    }\n    "S-2-4'))
        self.commit()
        key = self.key_of()

        foreign = self.gone("--judge", self.judge([{"key": key, "verdict": "covered", "by": {"file": SPEC, "name": "S-2-2 отказ без права"}, "why": "так"}]))
        own = self.gone("--judge", self.judge([{"key": key, "verdict": "covered", "by": {"file": SPEC, "name": "S-2-3 новый повтор"}, "why": "так"}]))

        self.assertEqual(foreign["judge"]["refused"], "сценарий high S-2-3 — нужен тест-замена с тем же id или пункт спеки задачи, который его называет")
        self.assertEqual(own["explained"]["by"], "judge")


if __name__ == "__main__":
    unittest.main()
