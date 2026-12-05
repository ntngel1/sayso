import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest

import yaml

from sayso import draft_pack, rounds, validate

CHANGE = {"task": "KO-7", "capability": "orders", "goal": "Клиент отменяет заказ сам", "touches": ["refunds: возврат билетов не меняется"], "repos": ["online"]}

SCENARIOS = [
    {"id": "S-7-1", "title": "Отмена до сборки проходит", "given": "заказ оплачен, касса не начала сборку",
     "when": "клиент запрашивает отмену", "then": "ответ 200, заказ refunded", "kind": "new", "risk": "high",
     "source": "jira", "decisions": ["D-7-1"], "requires": {"decision": "D-7-1", "option": "a"}},
    {"id": "S-7-2", "title": "Отмена после сборки отклоняется", "given": "заказ оплачен, касса собрала заказ",
     "when": "клиент запрашивает отмену", "then": "ответ 409, заказ не меняется", "kind": "new", "risk": "high",
     "source": "agent-proposal", "negative_of": "S-7-1"},
    {"id": "S-7-3", "title": "Возврат билетов по-прежнему проходит", "given": "билет оплачен",
     "when": "клиент возвращает билет", "then": "ответ 200, билет refunded", "kind": "guard", "risk": "medium",
     "source": "agent-proposal"},
]

DECISIONS = [{"id": "D-7-1", "title": "Граница отмены", "question": "до какого момента клиент отменяет заказ?",
              "options": [{"id": "a", "text": "до сборки", "consequence": "зависит от кассы"},
                          {"id": "b", "text": "пять минут", "consequence": "можно отменить собранный"}],
              "recommendation": "a", "kind": "fork", "raised": "spec", "blocking": True,
              "scenarios": ["S-7-1"], "assumptions": ["A-7-1"]}]

ASSUMPTIONS = [{"id": "A-7-1", "title": "Касса меняет статус при сборке", "assumption": "касса ставит Status 3, когда начинает сборку",
                "system": "касса", "status": "unverified", "severity": "high", "verify_by": "probe-stage"}]


def edited(items, item_id, **fields):
    return [{**item, **fields} if item["id"] == item_id else item for item in items]


class DraftCheckFixture(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.draft = Path(self.tmp.name) / "KO-7"
        self.draft.mkdir()
        self.write()

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, scenarios=SCENARIOS, decisions=DECISIONS, assumptions=ASSUMPTIONS, change=CHANGE, matrix=None):
        files = {"change.yaml": change, "scenarios.yaml": scenarios, "decisions.yaml": decisions, "assumptions.yaml": assumptions,
                 "matrix-candidate.yaml": matrix}
        for name, data in files.items():
            if data is not None:
                (self.draft / name).write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False))

    def check(self):
        return validate.check_draft(self.draft)


class DraftCheckErrorsTests(DraftCheckFixture):

    def test_verification_plan_requires_the_observation_criterion_environment_and_owner(self):
        self.write(assumptions=[{**ASSUMPTIONS[0], "verification_plan": {"owner": ["agent"], "expected": " "}}])
        errors = self.check().errors
        for field in ("owner", "environment", "expected"):
            self.assertTrue(any(f"verification_plan.{field}" in message for message in errors))

    def test_clean_draft_has_no_errors_and_no_warnings(self):
        report = self.check()

        self.assertEqual((report.errors, report.warnings), ([], []))

    def test_id_repeated_between_files_is_an_error(self):
        self.write(assumptions=[{**ASSUMPTIONS[0], "id": "D-7-1"}], decisions=edited(DECISIONS, "D-7-1", assumptions=[]))

        self.assertIn("assumptions.yaml:D-7-1: id D-7-1 уже есть в decisions.yaml", self.check().errors)

    def test_item_without_id_is_an_error(self):
        self.write(assumptions=[*ASSUMPTIONS, {**ASSUMPTIONS[0], "id": None, "title": "Касса без id"}])

        self.assertIn("assumptions.yaml: пункт без id: «Касса без id»", self.check().errors)

    def test_scenario_without_required_fields_is_an_error(self):
        self.write(scenarios=edited(SCENARIOS, "S-7-2", title="", then="", risk=None))

        errors = self.check().errors

        self.assertIn("scenarios.yaml:S-7-2: нет полей then, risk", errors)
        self.assertIn("scenarios.yaml:S-7-2: нет короткого названия title", errors)

    def test_decision_with_one_option_is_an_error(self):
        self.write(decisions=edited(DECISIONS, "D-7-1", options=DECISIONS[0]["options"][:1]))

        self.assertIn("decisions.yaml:D-7-1: вариантов 1, у развилки их не меньше двух", self.check().errors)

    def test_assumption_without_required_fields_is_an_error(self):
        self.write(assumptions=edited(ASSUMPTIONS, "A-7-1", system="", severity=None))

        self.assertIn("assumptions.yaml:A-7-1: нет полей system, severity", self.check().errors)

    def test_unknown_enum_values_are_errors(self):
        self.write(scenarios=edited(SCENARIOS, "S-7-2", kind="old", risk="huge", source="slack"),
                   decisions=edited(DECISIONS, "D-7-1", raised="chat"), assumptions=edited(ASSUMPTIONS, "A-7-1", status="maybe", severity="big"))

        errors = self.check().errors

        self.assertIn("scenarios.yaml:S-7-2: вид 'old', допустимо: changed, guard, new", errors)
        self.assertIn("scenarios.yaml:S-7-2: риск 'huge', допустимо: high, low, medium", errors)
        self.assertIn("scenarios.yaml:S-7-2: источник 'slack', допустимо: agent-proposal, jira, owner, rebase", errors)
        self.assertIn("decisions.yaml:D-7-1: raised 'chat', допустимо: implementation, rebase, spec", errors)
        self.assertIn("assumptions.yaml:A-7-1: статус 'maybe', допустимо: confirmed, contradicted, unverified", errors)
        self.assertIn("assumptions.yaml:A-7-1: важность 'big', допустимо: high, low, medium", errors)

    def test_requires_unknown_decision_or_option_is_an_error(self):
        self.write(scenarios=[*edited(SCENARIOS, "S-7-2", requires={"decision": "D-7-9", "option": "a"}),
                              {**SCENARIOS[1], "id": "S-7-4", "given": "заказ выдан", "requires": {"decision": "D-7-1", "option": "z"}}])

        errors = self.check().errors

        self.assertIn("scenarios.yaml:S-7-2: requires: развилки D-7-9 нет в decisions.yaml", errors)
        self.assertIn("scenarios.yaml:S-7-4: requires: в D-7-1 нет варианта 'z'", errors)

    def test_scenario_links_to_missing_items_are_errors(self):
        self.write(scenarios=edited(SCENARIOS, "S-7-2", negative_of="S-7-9", rule="D-7-8", exclusive_with=["S-7-7"],
                                    decisions=["D-7-6"], superseded_by="S-7-5"))

        errors = self.check().errors

        self.assertIn("scenarios.yaml:S-7-2: negative_of: сценария S-7-9 нет в scenarios.yaml", errors)
        self.assertIn("scenarios.yaml:S-7-2: rule: развилки D-7-8 нет в decisions.yaml", errors)
        self.assertIn("scenarios.yaml:S-7-2: exclusive_with: сценария S-7-7 нет в scenarios.yaml", errors)
        self.assertIn("scenarios.yaml:S-7-2: decisions: развилки D-7-6 нет в decisions.yaml", errors)
        self.assertIn("scenarios.yaml:S-7-2: superseded_by: сценария S-7-5 нет в scenarios.yaml", errors)

    def test_decision_links_to_missing_items_are_errors(self):
        self.write(decisions=edited(DECISIONS, "D-7-1", scenarios=["S-7-9"], assumptions=["A-7-9"], supersedes="D-7-9",
                                    recommendation="z", implemented="y"))

        errors = self.check().errors

        self.assertIn("decisions.yaml:D-7-1: scenarios: пункта S-7-9 нет в scenarios.yaml", errors)
        self.assertIn("decisions.yaml:D-7-1: assumptions: пункта A-7-9 нет в assumptions.yaml", errors)
        self.assertIn("decisions.yaml:D-7-1: supersedes: развилки D-7-9 нет в decisions.yaml", errors)
        self.assertIn("decisions.yaml:D-7-1: recommendation: варианта 'z' среди вариантов нет", errors)
        self.assertIn("decisions.yaml:D-7-1: implemented: варианта 'y' среди вариантов нет", errors)

    def test_option_rewrites_of_missing_scenario_is_an_error(self):
        options = [{**DECISIONS[0]["options"][0], "rewrites": ["S-7-1"]}, {**DECISIONS[0]["options"][1], "rewrites": ["S-7-9"]}]
        self.write(decisions=edited(DECISIONS, "D-7-1", options=options))

        errors = [error for error in self.check().errors if "rewrites" in error]

        self.assertEqual(errors, ["decisions.yaml:D-7-1: rewrites варианта b: сценария S-7-9 нет в scenarios.yaml"])

    def test_supersedes_of_other_task_is_left_to_capability(self):
        self.write(decisions=edited(DECISIONS, "D-7-1", supersedes="D-6100-4"))

        self.assertEqual(self.check().errors, [])

    def test_one_sided_exclusive_with_is_a_warning(self):
        self.write(scenarios=edited(SCENARIOS, "S-7-1", exclusive_with=["S-7-2"]))

        self.assertIn("scenarios.yaml:S-7-1: exclusive_with не взаимен: S-7-2 не исключает S-7-1; в очереди пара и так взаимна", self.check().warnings)

    def test_new_scenario_without_negative_sibling_is_an_error(self):
        self.write(scenarios=edited(SCENARIOS, "S-7-2", negative_of=None))

        self.assertIn("scenarios.yaml:S-7-1: new без негативного брата: ни один сценарий не ссылается на него через negative_of",
                      self.check().errors)

    def test_new_scenario_of_rule_is_covered_by_negative_of_another_consequence(self):
        consequence = {**SCENARIOS[0], "id": "S-7-4", "title": "Отмена из админки проходит", "when": "админ запрашивает отмену",
                       "rule": "D-7-1", "requires": None}
        self.write(scenarios=[*edited(SCENARIOS, "S-7-1", rule="D-7-1"), consequence])

        self.assertEqual(self.check().errors, [])

    def test_touches_without_guard_scenarios_is_an_error(self):
        self.write(scenarios=edited(SCENARIOS, "S-7-3", kind="changed"))

        self.assertIn("change.yaml: touches: пунктов 1, а guard-сценариев нет", self.check().errors)

    def test_same_given_and_when_with_other_then_is_a_contradiction(self):
        twin = {**SCENARIOS[1], "id": "S-7-4", "given": "Заказ  оплачен, касса собрала ЗАКАЗ", "then": "ответ 200, заказ refunded"}
        self.write(scenarios=[*SCENARIOS, twin])

        self.assertIn("scenarios.yaml:S-7-2: противоречие или недостающая ветвь: у S-7-4 те же given и when, а then другой; "
                      "разведи их exclusive_with или requires", self.check().errors)

    def test_same_given_and_when_in_exclusive_pair_is_not_a_contradiction(self):
        twin = {**SCENARIOS[1], "id": "S-7-4", "then": "ответ 200, заказ refunded", "exclusive_with": ["S-7-2"]}
        self.write(scenarios=[*edited(SCENARIOS, "S-7-2", exclusive_with=["S-7-4"]), twin])

        self.assertEqual(self.check().errors, [])

    def test_same_given_and_when_in_other_options_of_one_fork_is_not_a_contradiction(self):
        twin = {**SCENARIOS[0], "id": "S-7-4", "then": "ответ 409, заказ не меняется", "requires": {"decision": "D-7-1", "option": "b"},
                "kind": "changed"}
        self.write(scenarios=[*SCENARIOS, twin])

        self.assertEqual(self.check().errors, [])

    def test_matrix_cell_with_bare_na_is_an_error_and_na_with_reason_passes(self):
        self.write(matrix={"dimensions": {"ответ кассы": ["отказ", "недоступна"]},
                           "cells": [{"cell": "отказ", "na": "n/a"}, {"cell": "недоступна", "na": "n/a", "note": "касса не участвует"},
                                     {"ответ кассы": "таймаут", "scenario": "n/a"}]})

        errors = self.check().errors

        self.assertEqual(errors, ["matrix-candidate.yaml:отказ: n/a без причины", "matrix-candidate.yaml:ответ кассы=таймаут: n/a без причины"])

    def test_matrix_cell_with_missing_scenario_is_an_error(self):
        self.write(matrix={"cells": [{"cell": "отказ", "scenarios": ["S-7-2", "S-7-9"]}]})

        self.assertEqual(self.check().errors, ["matrix-candidate.yaml:отказ: сценария S-7-9 нет в scenarios.yaml"])


class DraftCheckWarningsTests(DraftCheckFixture):

    def test_draft_without_capability_is_a_warning(self):
        self.write(change={key: value for key, value in CHANGE.items() if key != "capability"})

        report = self.check()

        self.assertEqual(report.errors, [])
        self.assertIn("change.yaml: нет capability: после мержа задача будет действовать под именем задачи строчными", report.warnings)

    def test_capability_of_more_than_one_word_is_an_error(self):
        self.write(change={**CHANGE, "capability": "bar orders"})

        self.assertIn("change.yaml: capability: 'bar orders' — ожидается одно слово (буквы, цифры, «-», «_», «.»)", self.check().errors)

    def test_fewer_guards_than_touches_is_a_warning(self):
        self.write(change={**CHANGE, "touches": [*CHANGE["touches"], "refunds: коды ошибок без изменений"]})

        self.assertEqual(self.check().warnings, ["change.yaml: touches: пунктов 2, а guard-сценариев 1"])

    def test_fork_with_dependent_scenarios_but_not_blocking_is_a_warning(self):
        self.write(decisions=edited(DECISIONS, "D-7-1", blocking=False))

        self.assertEqual(self.check().warnings, ["decisions.yaml:D-7-1: от неё через requires зависят S-7-1, а blocking не true"])

    def test_spec_fork_without_recommendation_is_a_warning(self):
        self.write(decisions=edited(DECISIONS, "D-7-1", recommendation=None, raised=None))

        self.assertEqual(self.check().warnings, ["decisions.yaml:D-7-1: нет recommendation у развилки raised: spec"])

    def test_option_consequence_about_change_cost_only_is_a_warning(self):
        decisions = edited(DECISIONS, "D-7-1", options=[{"id": "a", "text": "как сейчас", "consequence": "без изменений контрактов"},
                                                       {"id": "b", "text": "новый код", "consequence": "партнёр видит новый код на /cancel/check"}])
        self.write(decisions=decisions)

        self.assertEqual(self.check().warnings, ["decisions.yaml:D-7-1: consequence варианта a говорит только о цене правки — опиши поведение системы при этом варианте"])

    def test_then_about_a_call_is_a_warning(self):
        self.write(scenarios=edited(SCENARIOS, "S-7-2", then="Вызывается RefundService с кодом 34"))

        self.assertEqual(self.check().warnings, ["scenarios.yaml:S-7-2: then начинается с вызова: это не исход, видимый снаружи "
                                                 "(ответ, документ, внешний вызов, алерт)"])

    def test_vague_words_are_warnings_with_field_and_word(self):
        self.write(scenarios=edited(SCENARIOS, "S-7-2", given="заказ оплачен, касса работает нормально",
                                    then="деньги возвращаются Быстро на соответствующую карту"))

        self.assertEqual(self.check().warnings, ["scenarios.yaml:S-7-2: given: расплывчатое «нормально» — два человека прочтут по-разному",
                                                 "scenarios.yaml:S-7-2: then: расплывчатое «быстро» — два человека прочтут по-разному",
                                                 "scenarios.yaml:S-7-2: then: расплывчатое «соответствующую» — два человека прочтут по-разному"])

    def test_long_title_or_title_with_period_is_a_warning(self):
        self.write(scenarios=edited(SCENARIOS, "S-7-2", title="Отмена после сборки заказа кассой у клиента всегда отклоняется"),
                   assumptions=edited(ASSUMPTIONS, "A-7-1", title="Касса меняет статус."))

        self.assertEqual(self.check().warnings, [
            "scenarios.yaml:S-7-2: название длиннее 60 символов: «Отмена после сборки заказа кассой у клиента всегда отклоняется»",
            "scenarios.yaml:S-7-2: название длиннее 8 слов: «Отмена после сборки заказа кассой у клиента всегда отклоняется»",
            "assumptions.yaml:A-7-1: название с точкой: «Касса меняет статус.»"])


class DraftRetiredTests(DraftCheckFixture):

    SIDE_EFFECT = {"id": "S-7-4", "title": "Отказ в отмене не пишет аудит", "given": "у клиента нет права отмены собранного заказа",
                   "when": "запрос отклонён: ответ 409 cashbox_already_assembled", "then": "записи об отмене в аудите нет",
                   "kind": "new", "risk": "low", "source": "agent-proposal", "negative_of": "S-7-1"}

    def test_signed_scenario_removed_from_the_file_is_an_error(self):
        (self.draft / "approvals.yaml").write_text(yaml.safe_dump([{"id": "S-7-9", "hash": "000000000000", "verdict": "approved"}]))

        self.assertIn("scenarios.yaml:S-7-9: подписанный сценарий S-7-9 исчез из спеки: пометь retired с причиной и moved_to или верни",
                      self.check().errors)

    def test_retired_scenario_moved_to_unknown_scenario_is_an_error(self):
        self.write(scenarios=edited(SCENARIOS, "S-7-2", retired={"by": "D-7-1", "moved_to": ["S-7-1", "S-7-8"], "note": "отказ — в S-7-1"}))

        self.assertEqual(self.check().errors, ["scenarios.yaml:S-7-2: retired.moved_to: сценария S-7-8 нет в scenarios.yaml"])

    def test_retired_moved_to_as_string_is_an_error(self):
        self.write(scenarios=edited(SCENARIOS, "S-7-2", retired={"by": "D-7-1", "moved_to": "S-7-1", "note": "отказ — в S-7-1"}))

        self.assertEqual(self.check().errors, ["scenarios.yaml:S-7-2: retired.moved_to: 'S-7-1', ожидается список сценариев"])

    def test_negative_outcome_of_another_scenario_outcome_is_a_side_effect_warning(self):
        self.write(scenarios=[*edited(SCENARIOS, "S-7-2", then="ответ 409 cashbox_already_assembled, заказ не меняется"), self.SIDE_EFFECT])

        self.assertIn("scenarios.yaml:S-7-4: S-7-4 похоже на побочное следствие S-7-2: перенеси его Тогда в S-7-2 или оставь с обоснованием",
                      self.check().warnings)

    def test_plain_negative_brother_is_not_a_side_effect(self):
        self.write(scenarios=edited(SCENARIOS, "S-7-2", then="заказ не меняется"))

        self.assertEqual([warning for warning in self.check().warnings if "побочное" in warning], [])

    def test_retired_side_effect_is_not_warned(self):
        self.write(scenarios=[*edited(SCENARIOS, "S-7-2", then="ответ 409 cashbox_already_assembled, заказ не меняется"),
                              {**self.SIDE_EFFECT, "retired": {"by": "отказ по правам — в S-7-2", "moved_to": ["S-7-2"]}}])

        self.assertEqual(self.check().warnings, [])


class DraftCheckCommandTests(DraftCheckFixture):

    def run_main(self, module, argv):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = module.main(argv)
        return code, output.getvalue()

    def test_json_lists_errors_and_warnings_and_exits_with_one_on_errors(self):
        self.write(scenarios=edited(SCENARIOS, "S-7-2", negative_of=None), decisions=edited(DECISIONS, "D-7-1", blocking=False))

        code, output = self.run_main(validate, ["draft", "--spec", str(self.draft), "--json"])

        found = json.loads(output)
        self.assertEqual(code, 1)
        self.assertIn({"where": "scenarios.yaml:S-7-1", "message": "new без негативного брата: ни один сценарий не ссылается на него через negative_of"},
                      found["errors"])
        self.assertEqual(found["warnings"], [{"where": "decisions.yaml:D-7-1", "message": "от неё через requires зависят S-7-1, а blocking не true"}])

    def test_clean_draft_passes_with_zero_code(self):
        self.assertEqual(self.run_main(validate, ["draft", "--spec", str(self.draft)]), (0, "Черновик в порядке\n"))

    def test_draft_pack_refuses_draft_with_errors_without_force(self):
        self.write(scenarios=edited(SCENARIOS, "S-7-2", negative_of=None))
        out = Path(self.tmp.name) / "pack"

        code, output = self.run_main(draft_pack, ["--draft", str(self.draft), "--out", str(out), "--head", "abc"])

        self.assertEqual(code, 1)
        self.assertIn("new без негативного брата", output)
        self.assertFalse((out / "claims.json").exists())

    def test_draft_pack_builds_draft_with_errors_under_force(self):
        self.write(scenarios=edited(SCENARIOS, "S-7-2", negative_of=None))
        out = Path(self.tmp.name) / "pack"

        code, _ = self.run_main(draft_pack, ["--draft", str(self.draft), "--out", str(out), "--head", "abc", "--force"])

        self.assertEqual(code, 0)
        self.assertTrue((out / "claims.json").exists())

    def test_draft_pack_prints_warnings_and_builds(self):
        self.write(decisions=edited(DECISIONS, "D-7-1", blocking=False))
        out = Path(self.tmp.name) / "pack"

        code, output = self.run_main(draft_pack, ["--draft", str(self.draft), "--out", str(out), "--head", "abc"])

        self.assertEqual(code, 0)
        self.assertIn("decisions.yaml:D-7-1: от неё через requires зависят S-7-1, а blocking не true", output)
        self.assertTrue((out / "claims.json").exists())



CHANGED = {"id": "S-7-4", "title": "Отмена отвечает 202", "given": "заказ оплачен, касса не начала сборку, клиент из партнёрского API",
           "when": "клиент запрашивает отмену", "then": "ответ 202, заказ refunded", "kind": "changed", "risk": "medium", "source": "jira"}


class DraftReplacesTests(DraftCheckFixture):

    def setUp(self):
        super().setUp()
        changes = Path(self.tmp.name) / "spec" / "changes"
        changes.mkdir(parents=True)
        self.draft = self.draft.rename(changes / "KO-7")
        (changes.parent / "orders").mkdir()
        (changes.parent / "orders" / "scenarios.yaml").write_text(yaml.safe_dump([{"id": "S-6-1", "title": "Отмена отвечает 200"}], allow_unicode=True))

    def messages(self, scenario):
        self.write(scenarios=[*SCENARIOS, scenario])
        report = self.check()
        return report.errors, report.warnings

    def test_changed_without_replaces_is_a_warning(self):
        errors, warnings = self.messages(CHANGED)

        self.assertEqual(errors, [])
        self.assertIn("scenarios.yaml:S-7-4: changed без replaces: что он заменяет?", warnings)

    def test_replaces_on_scenario_that_is_not_changed_is_an_error(self):
        errors, _ = self.messages({**CHANGED, "kind": "guard", "replaces": "S-6-1"})

        self.assertIn("scenarios.yaml:S-7-4: replaces у сценария kind: guard; заменяет только changed", errors)

    def test_replaces_of_capability_scenario_passes_and_of_unknown_one_is_an_error(self):
        self.assertEqual(self.messages({**CHANGED, "replaces": "S-6-1"}), ([], []))

        errors, _ = self.messages({**CHANGED, "replaces": "S-6-9"})

        self.assertIn("scenarios.yaml:S-7-4: replaces: сценария S-6-9 нет в действующей спеке: ни в spec/<capability>/, ни во влитых spec/changes", errors)

    def test_replaces_outside_spec_folder_is_a_warning(self):
        self.draft = self.draft.rename(Path(self.tmp.name) / "KO-7")

        errors, warnings = self.messages({**CHANGED, "replaces": "S-6-1"})

        self.assertEqual(errors, [])
        self.assertIn("scenarios.yaml:S-7-4: replaces: каталога spec/ над черновиком нет, S-6-1 не проверить", warnings)

    def test_replaces_of_scenario_already_superseded_by_other_task_is_a_warning(self):
        (self.draft.parent.parent / "orders" / "scenarios.yaml").write_text(
            yaml.safe_dump([{"id": "S-6-1", "title": "Отмена отвечает 200", "superseded_by": "S-8-2"}], allow_unicode=True))

        errors, warnings = self.messages({**CHANGED, "replaces": "S-6-1"})

        self.assertEqual(errors, [])
        self.assertIn("scenarios.yaml:S-7-4: S-6-1 уже замещён S-8-2: другая задача переписала его раньше, замещай S-8-2 или открой развилку", warnings)

    def test_supersedes_of_decision_already_superseded_by_other_task_is_a_warning(self):
        (self.draft.parent.parent / "orders" / "decisions.yaml").write_text(
            yaml.safe_dump([{"id": "D-6-2", "title": "Код отмены", "superseded_by": "D-8-1"}], allow_unicode=True))
        self.write(decisions=edited(DECISIONS, "D-7-1", supersedes="D-6-2"))

        warnings = self.check().warnings

        self.assertIn("decisions.yaml:D-7-1: D-6-2 уже замещён D-8-1: другая задача переписала его раньше, замещай D-8-1 или открой развилку", warnings)

LIGHT = {**CHANGE, "mode": "light", "facts": {"forks": 0, "irreversible": "no", "footprint": 4}}
LIGHT_SCENARIOS = [{key: value for key, value in item.items() if key not in ("decisions", "requires")} | {"risk": "medium"} for item in SCENARIOS]


class DraftModeTests(DraftCheckFixture):

    def write_light(self, change=LIGHT, scenarios=LIGHT_SCENARIOS, decisions=()):
        (self.draft / "assumptions.yaml").unlink()
        self.write(change=change, scenarios=scenarios, decisions=list(decisions))

    def test_clean_light_draft_without_assumptions_file_passes(self):
        self.write_light()

        report = self.check()

        self.assertEqual((report.errors, report.warnings), ([], []))

    def test_light_draft_with_fork_is_an_error(self):
        self.write_light(decisions=edited(DECISIONS, "D-7-1", scenarios=[], assumptions=[]))

        self.assertIn("change.yaml: mode: light, а в decisions.yaml развилки: D-7-1", self.check().errors)

    def test_light_draft_with_high_scenario_is_an_error(self):
        self.write_light(scenarios=edited(LIGHT_SCENARIOS, "S-7-2", risk="high"))

        self.assertEqual(self.check().errors, ["change.yaml: mode: light, а сценарии risk: high: S-7-2"])

    def test_light_draft_without_facts_is_an_error(self):
        self.write_light(change={**CHANGE, "mode": "light"})

        self.assertEqual(self.check().errors, ["change.yaml: mode: light без facts: forks, irreversible, footprint"])

    def test_light_draft_with_irreversible_step_is_an_error(self):
        self.write_light(change={**LIGHT, "facts": {**LIGHT["facts"], "irreversible": "фискализация"}})

        self.assertEqual(self.check().errors, ["change.yaml: facts.irreversible: 'фискализация'; light — только без необратимых шагов, no"])

    def test_light_facts_forks_not_matching_decisions_is_an_error(self):
        self.write_light(change={**LIGHT, "facts": {**LIGHT["facts"], "forks": 2}})

        self.assertEqual(self.check().errors, ["change.yaml: facts.forks: 2, а развилок в decisions.yaml 0"])

    def test_light_footprint_over_ten_files_is_a_warning(self):
        self.write_light(change={**LIGHT, "facts": {**LIGHT["facts"], "footprint": 11}})

        report = self.check()

        self.assertEqual(report.errors, [])
        self.assertEqual(report.warnings, ["change.yaml: facts.footprint: 11 файлов, для light больше 10: точно не full?"])

    def test_light_footprint_that_is_not_a_number_is_a_warning(self):
        self.write_light(change={**LIGHT, "facts": {**LIGHT["facts"], "footprint": "мало"}})

        report = self.check()

        self.assertEqual(report.errors, [])
        self.assertEqual(report.warnings, ["change.yaml: facts.footprint: 'мало', ожидается число файлов"])

    def test_unknown_mode_is_an_error(self):
        self.write(change={**CHANGE, "mode": "quick"})

        self.assertEqual(self.check().errors, ["change.yaml: режим 'quick', допустимо: full, light"])

    def test_abandoned_without_reason_is_an_error(self):
        self.write(change={**CHANGE, "abandoned": {"at": "2026-11-06", "by": "kirill"}})

        self.assertEqual(self.check().errors, ["change.yaml: abandoned без reason: почему брошено?"])



class RoundsCheckDraftTests(DraftCheckFixture):

    def test_rounds_check_prints_draft_errors_of_pack_spec_and_fails(self):
        pack = Path(self.tmp.name) / "pack"
        pack.mkdir()
        (pack / "pack.yaml").write_text(yaml.safe_dump({"spec": str(self.draft)}))
        self.write(scenarios=edited(SCENARIOS, "S-7-2", negative_of=None))
        rounds.create_round(pack, [{"id": "task:7"}], "abc", kind="question")
        rounds.write_json(rounds.rounds_dir(pack) / "1-response.json", {"round": 1, "items": [{"id": "task:7", "status": "answered", "text": "Да"}]})

        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = rounds.main(["check", "--inputs", str(pack), "--round", "1"])

        self.assertEqual(code, 1)
        self.assertIn("черновик: scenarios.yaml:S-7-1: new без негативного брата: ни один сценарий не ссылается на него через negative_of",
                      out.getvalue().splitlines())


if __name__ == "__main__":
    unittest.main()
