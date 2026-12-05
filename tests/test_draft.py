import contextlib
from datetime import datetime
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml

from sayso import approvals, draft_pack, questions, rounds, validate

GUARD = Path(__file__).parent.parent / "src" / "sayso" / "hooks" / "guard_approvals.py"
NOW = datetime(2026, 11, 4, 12, 30, 45)

SCENARIOS = '''# Возврат из админки
- id: S-1-1
  title: Админ возвращает продажу
  given: продажа оплачена
  when: >-
    админ вызывает
    возврат
  then: ответ 200, продажа refunded
  kind: new
  risk: high
  source: jira
  decisions: [D-1-1]
  negative_of: null
  tests: []

# Старые пути
- id: S-1-2
  title: Возврат без права отклонён
  given: админ без права
  when: админ вызывает возврат
  then: ответ 403
  kind: guard
  risk: medium
  source: agent-proposal
  repo: backend
  origin: a
  negative_of: S-1-1
  decisions: []
  tests:
    - {repo: online, name: "RefundSpec: отклоняет без права"}
'''

DECISIONS = [{"id": "D-1-1", "title": "Граница возврата", "question": "до какого момента можно вернуть",
              "options": [{"id": "a", "text": "до сборки", "consequence": "зависит от кассы"},
                          {"id": "b", "text": "пять минут", "consequence": "можно вернуть собранный"},
                          {"id": "c", "text": "всегда", "consequence": "касса может отказать"}],
              "recommendation": "b", "blocking": True, "scenarios": ["S-1-1"], "assumptions": ["A-1-1"]}]

ASSUMPTIONS = [{"id": "A-1-1", "system": "касса", "assumption": "Касса меняет статус при сборке, сразу",
                "code": "app/A.kt:2-3,5", "source": "код", "status": "unverified", "evidence": "",
                "probe": "собрать заказ на стенде", "impact_if_wrong": "вернём собранный", "severity": "high", "verify_by": "probe-stage"}]


class DraftFixture(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.git("init", "-q")
        (self.root / "app").mkdir()
        (self.root / "app" / "A.kt").write_text("\n".join(f"line {n}" for n in range(1, 11)))
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "base")
        self.head = self.git("rev-parse", "HEAD").strip()
        self.draft = self.root / "draft"
        self.pack = self.root / "pack"
        self.draft.mkdir()
        (self.draft / "change.yaml").write_text("task: KO-1\ngoal: Админ возвращает продажу\nrepos: [online]\n")
        (self.draft / "scenarios.yaml").write_text(SCENARIOS)
        self.write_draft(DECISIONS, ASSUMPTIONS)

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args):
        return subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=self.root,
                              capture_output=True, text=True, check=True).stdout

    def write_draft(self, decisions, assumptions):
        (self.draft / "decisions.yaml").write_text(yaml.safe_dump(decisions, allow_unicode=True))
        (self.draft / "assumptions.yaml").write_text(yaml.safe_dump(assumptions, allow_unicode=True))

    def convert(self, force=False):
        draft_pack.main(["--draft", str(self.draft), "--out", str(self.pack), "--head", self.head, *(["--force"] if force else [])])
        return {name: json.loads((self.pack / name).read_text()) for name in ("tour.json", "claims.json", "decisions.json", "assumptions.json", "pack.json")}

    def items(self, files, name):
        return {item["id"]: item for item in files[name]["items"]}


class DraftPackTests(DraftFixture):

    def test_scenario_keeps_given_when_then_as_separate_fields(self):
        claim = self.items(self.convert(), "claims.json")["S-1-1"]

        self.assertEqual((claim["given"], claim["when"], claim["then"]), ("продажа оплачена", "админ вызывает возврат", "ответ 200, продажа refunded"))

    def test_scenario_becomes_claim_with_code_from_linked_decision(self):
        claim = self.items(self.convert(), "claims.json")["S-1-1"]

        self.assertEqual(claim["claim"], "Дано продажа оплачена / Когда админ вызывает возврат / Тогда ответ 200, продажа refunded")
        self.assertEqual(claim["code"], ["app/A.kt:2-3", "app/A.kt:5"])
        self.assertEqual(claim["evidence"], {"level": "none", "refs": []})
        self.assertEqual(claim["assumptions"], ["A-1-1"])
        self.assertEqual(claim["hash"], approvals.item_hash("scenario", approvals.load_draft(self.draft)["scenario"][0]))

    def test_note_describes_kind_source_origin_repo_and_positive_scenario(self):
        note = self.items(self.convert(), "claims.json")["S-1-2"]["note"]

        self.assertEqual(note, "Существующее поведение, обязано сохраниться; предложение агента; нашёл один черновик из двух; "
                               "репозиторий: backend; отказ для S-1-1 «Админ возвращает продажу»; "
                               "существующие тесты: RefundSpec: отклоняет без права.")

    def test_note_shows_rebase_proposal_and_hash_ignores_it(self):
        text = SCENARIOS.replace("  source: jira\n", "  source: rebase\n  rebase: {proposal: split, why: появился бар}\n")
        (self.draft / "scenarios.yaml").write_text(text)

        claim = self.items(self.convert(), "claims.json")["S-1-1"]

        self.assertEqual(claim["note"], "Новое поведение; из проверки ребейза; ребейз: разбить, появился бар; решения: D-1-1.")
        scenario = approvals.load_draft(self.draft)["scenario"][0]
        self.assertEqual(claim["hash"], approvals.item_hash("scenario", {key: value for key, value in scenario.items() if key != "rebase"}))

    def test_facts_of_negative_scenario_link_positive_one_in_order(self):
        facts = self.items(self.convert(), "claims.json")["S-1-2"]["facts"]

        self.assertEqual(facts, [
            {"label": "Вид", "text": "существующее поведение, обязано сохраниться"},
            {"label": "Источник", "text": "предложение агента · нашёл один черновик из двух"},
            {"label": "Пара", "text": "негативный сценарий к S-1-1 «Админ возвращает продажу»", "refs": ["S-1-1"]},
            {"label": "Тесты", "text": "RefundSpec: отклоняет без права"}])

    def test_facts_of_positive_scenario_list_its_negative_siblings(self):
        third = SCENARIOS.replace("S-1-2", "S-1-3").replace("Возврат без права отклонён", "Возврат чужой продажи отклонён").split("# Старые пути\n")[1]
        (self.draft / "scenarios.yaml").write_text(SCENARIOS + third)

        facts = self.items(self.convert(), "claims.json")["S-1-1"]["facts"]

        self.assertEqual([fact["label"] for fact in facts], ["Вид", "Источник", "Пара", "Развилки"])
        self.assertEqual(facts[2], {"label": "Пара", "text": "негативные сценарии: S-1-2 «Возврат без права отклонён» · S-1-3 «Возврат чужой продажи отклонён»",
                                    "refs": ["S-1-2", "S-1-3"]})
        self.assertEqual(facts[3], {"label": "Развилки", "text": "D-1-1", "refs": ["D-1-1"]})

    def test_facts_show_rebase_proposal_with_reason(self):
        text = SCENARIOS.replace("  source: jira\n", "  source: rebase\n  rebase: {proposal: change, why: появился бар}\n")
        (self.draft / "scenarios.yaml").write_text(text)

        facts = {fact["label"]: fact["text"] for fact in self.items(self.convert(), "claims.json")["S-1-1"]["facts"]}

        self.assertEqual(facts["Источник"], "из проверки ребейза")
        self.assertEqual(facts["Ребейз"], "изменить формулировку — появился бар")

    def test_guard_scenario_carries_its_tests_and_other_kinds_do_not(self):
        claims = self.items(self.convert(), "claims.json")

        self.assertEqual(claims["S-1-2"]["guard"], {"tests": ["RefundSpec: отклоняет без права"]})
        self.assertNotIn("guard", claims["S-1-1"])

    def test_guard_without_tests_has_empty_test_list(self):
        (self.draft / "scenarios.yaml").write_text(SCENARIOS.replace('  tests:\n    - {repo: online, name: "RefundSpec: отклоняет без права"}\n', "  tests: []\n"))

        self.assertEqual(self.items(self.convert(), "claims.json")["S-1-2"]["guard"], {"tests": []})

    def test_flows_follow_scenario_sections(self):
        files = self.convert()

        self.assertEqual([(flow["id"], flow["title"], flow["files"]) for flow in files["tour.json"]["flows"]],
                         [("f1", "Возврат из админки", ["app/A.kt:2-3", "app/A.kt:5"]), ("f2", "Старые пути", [])])
        self.assertEqual(self.items(files, "claims.json")["S-1-2"]["flow"], "f2")

    def test_decision_lists_options_in_draft_order_with_text_and_consequence_apart_and_recommended_marked(self):
        decision = self.items(self.convert(), "decisions.json")["D-1-1"]

        self.assertEqual(decision["decision"], "до какого момента можно вернуть.")
        self.assertTrue(decision["blocking"])
        self.assertEqual(decision["options"], [{"id": "a", "title": "до сборки", "consequence": "зависит от кассы"},
                                               {"id": "b", "title": "пять минут", "consequence": "можно вернуть собранный", "mark": "рекомендовано"},
                                               {"id": "c", "title": "всегда", "consequence": "касса может отказать"}])
        self.assertNotIn("context", decision)
        self.assertEqual(decision["recommendation"], "b")
        self.assertEqual(decision["raised"], "spec")
        self.assertNotIn("cause", decision)
        self.assertEqual(decision["alternatives"], ["до сборки — зависит от кассы", "всегда — касса может отказать"])
        self.assertEqual(decision["consequence"], "можно вернуть собранный")
        self.assertEqual((decision["source"], decision["claims"], decision["assumptions"]), ("agent", ["S-1-1"], ["A-1-1"]))

    def test_rebase_decision_without_recommendation_says_so_and_keeps_cause_and_origin(self):
        self.write_draft([{**DECISIONS[0], "recommendation": None, "blocking": False, "raised": "rebase",
                          "cause": "коммит a3c0ed821", "origin": "both"}], ASSUMPTIONS)

        decision = self.items(self.convert(), "decisions.json")["D-1-1"]

        self.assertEqual(decision["decision"], "до какого момента можно вернуть. Рекомендации нет.")
        self.assertIsNone(decision["recommendation"])
        self.assertEqual((decision["raised"], decision["cause"], decision["origin"]), ("rebase", "коммит a3c0ed821", "both"))
        self.assertFalse(any("mark" in option for option in decision["options"]))

    def test_implemented_option_is_marked_instead_of_recommended_and_passed_to_pack(self):
        self.write_draft([{**DECISIONS[0], "raised": "implementation", "implemented": "a", "cause": "Refund.scala:142"}], ASSUMPTIONS)

        decision = self.items(self.convert(), "decisions.json")["D-1-1"]

        self.assertEqual([option.get("mark") for option in decision["options"]], ["реализовано", None, None])
        self.assertEqual((decision["implemented"], decision["raised"], decision["cause"]), ("a", "implementation", "Refund.scala:142"))

    def test_option_rewrites_are_passed_to_pack_and_do_not_change_hash(self):
        before = self.items(self.convert(), "decisions.json")["D-1-1"]["hash"]
        options = [DECISIONS[0]["options"][0], {**DECISIONS[0]["options"][1], "rewrites": ["S-1-1"]}, DECISIONS[0]["options"][2]]
        self.write_draft([{**DECISIONS[0], "options": options}], ASSUMPTIONS)

        decision = self.items(self.convert(), "decisions.json")["D-1-1"]

        self.assertEqual([option.get("rewrites") for option in decision["options"]], [None, ["S-1-1"], None])
        self.assertEqual(decision["hash"], before)

    def test_decision_context_is_passed_apart_from_question_and_does_not_change_hash(self):
        before = self.items(self.convert(), "decisions.json")["D-1-1"]["hash"]
        self.write_draft([{**DECISIONS[0], "context": "по D-1-0 касса\n уже отменила"}], ASSUMPTIONS)

        decision = self.items(self.convert(), "decisions.json")["D-1-1"]

        self.assertEqual((decision["decision"], decision["context"]), ("до какого момента можно вернуть.", "по D-1-0 касса уже отменила"))
        self.assertEqual(decision["hash"], before)

    def test_decision_from_task_question_is_passed_to_pack_and_does_not_change_hash(self):
        before = self.items(self.convert(), "decisions.json")["D-1-1"]["hash"]
        self.write_draft([{**DECISIONS[0], "from": "task:7"}], ASSUMPTIONS)

        decision = self.items(self.convert(), "decisions.json")["D-1-1"]

        self.assertEqual((decision["from"], decision["hash"]), ("task:7", before))

    def test_assumption_gets_title_probe_and_verification_method(self):
        assumption = self.items(self.convert(), "assumptions.json")["A-1-1"]

        self.assertEqual(assumption["title"], "Касса меняет статус при сборке")
        self.assertEqual(assumption["probe"], {"query": "собрать заказ на стенде", "result": ""})
        self.assertEqual(assumption["evidence"], "Как проверить до кода: проба на стенде")
        self.assertEqual(assumption["verify_by"], "probe-stage")

    def test_pack_summary_counts_every_item(self):
        summary = self.convert()["pack.json"]

        self.assertEqual((summary["title"], summary["subtitle"], summary["total"], summary["draft"]), ("Черновик спеки KO-1", "Админ возвращает продажу", 4, True))


class UnsignedPackTests(DraftFixture):

    def sign_file(self, entries):
        (self.draft / "approvals.yaml").write_text(yaml.safe_dump(entries, allow_unicode=True))

    def signature(self, kind, item, **signed):
        return {"id": item["id"], "hash": approvals.item_hash(kind, item), "by": "kirill", "at": "2026-11-04T11:11", **signed}

    def convert_unsigned(self):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            draft_pack.main(["--draft", str(self.draft), "--out", str(self.pack), "--head", self.head, "--unsigned"])
        files = {name: json.loads((self.pack / name).read_text()) for name in ("tour.json", "claims.json", "decisions.json", "assumptions.json")}
        return files, output.getvalue()

    def test_unsigned_pack_keeps_only_items_without_signature_and_unlinks_signed_ones(self):
        draft = approvals.load_draft(self.draft)
        self.sign_file([self.signature("scenario", draft["scenario"][1], verdict="approved"),
                        self.signature("decision", draft["decision"][0], chosen="b", chosen_via="recommendation"),
                        self.signature("assumption", draft["assumption"][0], verdict="approved")])

        files, output = self.convert_unsigned()

        claims = self.items(files, "claims.json")
        self.assertEqual((list(claims), files["decisions.json"]["items"], files["assumptions.json"]["items"]), (["S-1-1"], [], []))
        facts = {fact["label"]: fact for fact in claims["S-1-1"]["facts"]}
        self.assertEqual((facts["Развилки"]["text"], facts["Развилки"]["refs"]), ("D-1-1", []))
        self.assertEqual(facts["Пара"]["refs"], [])
        self.assertEqual([flow["title"] for flow in files["tour.json"]["flows"]], ["Возврат из админки"])
        self.assertIn("Без подписи (1): S-1-1", output)
        self.assertEqual(validate.validate(self.root, self.pack, "HEAD", self.head, draft=True).errors, [])

    def test_item_signed_by_previous_text_is_packed_with_old_signature(self):
        draft = approvals.load_draft(self.draft)
        self.sign_file([{**self.signature("scenario", draft["scenario"][0], verdict="approved"), "hash": "000000000000"},
                        self.signature("scenario", draft["scenario"][1], verdict="approved"),
                        {**self.signature("decision", draft["decision"][0], chosen="a", chosen_via="manual"), "hash": "000000000000"},
                        self.signature("assumption", draft["assumption"][0], verdict="approved")])

        files, output = self.convert_unsigned()

        self.assertEqual(self.items(files, "claims.json")["S-1-1"]["stale"], "текст изменился после подписи: было «верно», kirill 2026-11-04T11:11")
        self.assertEqual(self.items(files, "decisions.json")["D-1-1"]["stale"], "текст изменился после подписи: было «вариант a», kirill 2026-11-04T11:11")
        self.assertEqual(self.items(files, "decisions.json")["D-1-1"]["claims"], ["S-1-1"])
        self.assertIn("Подпись по прежнему тексту (2): S-1-1, D-1-1", output)

    def test_without_approvals_every_item_is_unsigned(self):
        files, _ = self.convert_unsigned()

        self.assertEqual([len(files[name]["items"]) for name in ("claims.json", "decisions.json", "assumptions.json")], [2, 1, 1])
        self.assertNotIn("stale", self.items(files, "claims.json")["S-1-1"])

    def test_decision_lists_its_scenarios_as_links(self):
        files = self.convert()

        fact = self.items(files, "decisions.json")["D-1-1"]["facts"][0]
        self.assertEqual(fact, {"label": "Сценарии", "text": "S-1-1 «Админ возвращает продажу»", "refs": ["S-1-1"]})


BRANCHES = """
- id: S-1-3
  title: Собранную продажу не вернуть
  given: продажа собрана
  when: админ вызывает возврат
  then: ответ 409
  kind: new
  risk: high
  source: jira
  negative_of: S-1-1
  decisions: [D-1-1]
  requires: {decision: D-1-1, option: a}
  exclusive_with: [S-1-4]

- id: S-1-4
  title: Собранную продажу вернуть через кассу
  given: продажа собрана и касса доступна
  when: админ вызывает возврат
  then: ответ 200, касса получила возврат
  kind: changed
  risk: high
  source: jira
"""


class BranchPackTests(DraftFixture):

    def setUp(self):
        super().setUp()
        (self.draft / "scenarios.yaml").write_text(SCENARIOS + BRANCHES)
        self.spec = approvals.load_draft(self.draft)

    def sign(self, *entries):
        (self.draft / "approvals.yaml").write_text(yaml.safe_dump(list(entries), allow_unicode=True))

    def signature(self, kind, item_id, **signed):
        item = next(item for item in self.spec[kind] if item["id"] == item_id)
        return {"id": item_id, "hash": approvals.item_hash(kind, item), "by": "kirill", "at": "2026-11-04T11:11", **signed}

    def claims(self):
        with contextlib.redirect_stdout(io.StringIO()):
            return self.items(self.convert(), "claims.json")

    def test_claim_carries_requires_and_symmetric_exclusive_with(self):
        claims = self.claims()

        self.assertEqual((claims["S-1-3"]["requires"], claims["S-1-3"]["exclusive_with"]), ({"decision": "D-1-1", "option": "a"}, ["S-1-4"]))
        self.assertEqual((claims["S-1-4"]["requires"], claims["S-1-4"]["exclusive_with"]), (None, ["S-1-3"]))

    def test_branch_fields_do_not_change_signature_hash(self):
        scenario = next(item for item in self.spec["scenario"] if item["id"] == "S-1-3")
        bare = {key: value for key, value in scenario.items() if key not in ("requires", "exclusive_with")}

        self.assertEqual(self.claims()["S-1-3"]["hash"], approvals.item_hash("scenario", bare))

    def test_scenario_of_unsigned_fork_waits_for_it(self):
        claim = self.claims()["S-1-3"]

        self.assertEqual((claim["queue_state"], claim["queue_reason"]), ("waits_decision", "ждёт D-1-1"))

    def test_scenario_of_another_signed_option_is_dropped(self):
        self.sign(self.signature("decision", "D-1-1", chosen="b", chosen_via="recommendation"))

        claim = self.claims()["S-1-3"]

        self.assertEqual((claim["queue_state"], claim["queue_reason"]), ("dropped", "выпал: D-1-1 = b"))

    def test_scenario_of_signed_option_has_no_branch_state(self):
        self.sign(self.signature("decision", "D-1-1", chosen="a", chosen_via="manual"))

        self.assertNotIn("queue_state", self.claims()["S-1-3"])

    def test_scenario_exclusive_with_signed_one_is_dropped(self):
        self.sign(self.signature("decision", "D-1-1", chosen="a", chosen_via="manual"), self.signature("scenario", "S-1-4", verdict="approved"))

        claim = self.claims()["S-1-3"]

        self.assertEqual((claim["queue_state"], claim["queue_reason"]), ("dropped", "выпал: подписан S-1-4"))

    def test_scenario_without_requires_gets_no_branch_state(self):
        claims = self.claims()

        self.assertEqual([key for key in ("queue_state", "queue_reason") if key in claims["S-1-1"]], [])


CHANGED = """
- id: S-1-3
  title: Возврат отвечает 202
  given: продажа оплачена картой
  when: админ вызывает возврат
  then: ответ 202, продажа refunded
  kind: changed
  risk: medium
  source: jira
  replaces: {replaces}
"""
REPLACED = [{"id": "S-0-1", "title": "Возврат отвечает 200", "given": "продажа оплачена картой", "when": "админ вызывает возврат",
             "then": "ответ 200, продажа refunded", "kind": "new"}]


class ReplacedCardTests(DraftFixture):

    def setUp(self):
        super().setUp()
        changes = self.root / "spec" / "changes"
        changes.mkdir(parents=True)
        self.draft = self.draft.rename(changes / "KO-1")
        (changes.parent / "orders").mkdir()
        (changes.parent / "orders" / "scenarios.yaml").write_text(yaml.safe_dump(REPLACED, allow_unicode=True))

    def replaced(self, replaces):
        (self.draft / "scenarios.yaml").write_text(SCENARIOS + CHANGED.format(replaces=replaces))
        with contextlib.redirect_stdout(io.StringIO()):
            files = self.convert(force=True)
        return self.items(files, "claims.json")["S-1-3"]["replaced"]

    def test_changed_scenario_carries_replaced_capability_text_with_word_diff(self):
        replaced = self.replaced("S-0-1")

        self.assertEqual((replaced["id"], replaced["title"], replaced["then"]), ("S-0-1", "Возврат отвечает 200", "ответ 200, продажа refunded"))
        self.assertEqual([(field["label"], field["ops"]) for field in replaced["fields"]],
                         [("Название", [["=", "Возврат отвечает"], ["-", "200"], ["+", "202"]]), ("Дано", None), ("Когда", None),
                          ("Тогда", [["=", "ответ"], ["-", "200,"], ["+", "202,"], ["=", "продажа refunded"]])])

    def test_replaced_scenario_missing_from_capabilities_is_marked_missing(self):
        self.assertEqual(self.replaced("S-0-9"), {"id": "S-0-9", "missing": True})

    def test_replaces_does_not_change_signature_hash(self):
        scenario = {**REPLACED[0], "kind": "changed"}

        self.assertEqual(approvals.item_hash("scenario", {**scenario, "replaces": "S-0-1"}), approvals.item_hash("scenario", scenario))

    @unittest.skipUnless(shutil.which("node"), "нужен node")
    def test_card_shows_replaced_text_with_word_diff_or_that_it_is_missing(self):
        template = (Path(draft_pack.__file__).parent / "templates" / "page_template.html").read_text()
        start = template.index("const opsHtml")
        source = template[start:template.index("function signedTextHtml", start)]
        script = f"""const esc = s => String(s ?? ''), sourceOf = e => e.claim || {{}};
{source}
const found = {{ claim: {{ replaced: {json.dumps(self.replaced("S-0-1"), ensure_ascii=False)} }} }};
const missing = {{ claim: {{ replaced: {{ id: "S-0-9", missing: true }} }} }};
console.log(JSON.stringify([replacedHtml(found), replacedHtml(missing), replacedHtml({{ claim: {{}} }})]));"""

        found, missing, none = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)

        self.assertIn("<b>Заменяет S-0-1 «Возврат отвечает 200»</b>", found)
        self.assertIn('<span class="d-same">ответ</span> <del>200,</del> <ins>202,</ins>', found)
        self.assertEqual((missing, none), ('<p class="c-desc">Заменяет S-0-9 — не найден в spec/</p>', ""))


class DraftValidateTests(DraftFixture):

    def errors(self):
        return validate.validate(self.root, self.pack, "HEAD", self.head, draft=True).errors

    def test_converted_draft_passes_without_diff_and_tests(self):
        self.convert()

        self.assertEqual(self.errors(), [])

    def test_draft_still_checks_code_lines_and_cross_ids(self):
        assumptions = [{**ASSUMPTIONS[0], "code": "app/A.kt:40"}]
        self.write_draft([{**DECISIONS[0], "scenarios": ["S-1-9"]}], assumptions)
        self.convert(force=True)

        errors = self.errors()

        self.assertIn("assumptions.json:A-1-1: app/A.kt:40: в файле всего 10 строк", errors)
        self.assertIn("decisions.json:D-1-1: утверждения S-1-9 нет в claims.json", errors)

    def test_draft_page_tells_console_it_shows_a_draft(self):
        self.convert()
        out = self.pack / "page.html"

        subprocess.run([sys.executable, "-m", "sayso.page", "--inputs", str(self.pack), "--head", self.head, "--title", "Черновик",
                        "--out", str(out), "--draft"], cwd=self.root, capture_output=True, text=True, check=True)

        self.assertTrue(json.loads((out.parent / "data.json").read_text())["draft"])
        self.assertTrue(json.loads((self.pack / "pack.json").read_text())["draft"])

    def test_implemented_outside_implementation_or_unknown_option_is_a_warning(self):
        self.write_draft([{**DECISIONS[0], "raised": "spec", "implemented": "z"}], ASSUMPTIONS)
        self.convert(force=True)

        report = validate.validate(self.root, self.pack, "HEAD", self.head, draft=True)

        self.assertEqual(report.errors, [])
        self.assertEqual(report.warnings, ["decisions.json:D-1-1: implemented задан при raised: spec, а поле — только для развилок исполнителя",
                                           "decisions.json:D-1-1: реализованного варианта z среди вариантов нет"])

    def test_implemented_existing_option_of_implementation_fork_has_no_warning(self):
        self.write_draft([{**DECISIONS[0], "raised": "implementation", "implemented": "a", "cause": "Refund.scala:142"}], ASSUMPTIONS)
        self.convert()

        self.assertEqual(validate.validate(self.root, self.pack, "HEAD", self.head, draft=True).warnings, [])

    def test_decision_from_field_passes_validation_without_warnings(self):
        self.write_draft([{**DECISIONS[0], "from": "task:7"}], ASSUMPTIONS)
        self.convert()

        report = validate.validate(self.root, self.pack, "HEAD", self.head, draft=True)

        self.assertEqual((report.errors, report.warnings), ([], []))

    def test_without_draft_mode_missing_code_is_an_error(self):
        self.convert()

        errors = validate.validate(self.root, self.pack, "HEAD", self.head).errors

        self.assertIn("claims.json:S-1-2: нет полей code", errors)


class ScopeTests(DraftFixture):

    def write_change(self, amendments=None):
        change = {"task": "KO-1", "capability": "refunds", "goal": "Админ возвращает продажу", "repos": ["online"],
                  "non_goals": ["Партнёрский API", "Письма о возврате", "Пушкинская карта"],
                  **({"amendments": amendments} if amendments is not None else {})}
        (self.draft / "change.yaml").write_text(yaml.safe_dump(change, allow_unicode=True))

    def owner_round(self, what="Шлём письмо о частичном возврате", index=1, kind="amendment"):
        return rounds.create_round(self.pack, [{"id": f"scope:{index}", "kind": "amendment", "non_goal": "Письма о возврате",
                                                "index": index, "what": what}], self.head, kind=kind)

    def amendment(self, **fields):
        return {"id": "AM-1-1", "at": "2026-11-07", "by": "agent", "what": "Шлём письмо о частичном возврате",
                "removes_non_goals": [1], "round": 1, **fields}

    def messages(self, report):
        return [*report.errors, *report.warnings]

    def page_data(self):
        out = self.pack / "page.html"
        subprocess.run([sys.executable, "-m", "sayso.page", "--inputs", str(self.pack), "--head", self.head, "--title", "Черновик",
                        "--out", str(out), "--draft"], cwd=self.root, capture_output=True, text=True, check=True)
        return json.loads((self.pack / "data.json").read_text())

    def test_draft_pack_writes_scope_with_indexes_and_amendment_of_removed_item(self):
        self.write_change([{"id": "AM-1-1", "at": datetime(2026, 11, 7).date(), "by": "kirill", "what": "Письма шлём", "removes_non_goals": [1]}])

        self.convert()

        scope = json.loads((self.pack / "scope.json").read_text())
        self.assertEqual(scope["head"], self.head)
        self.assertEqual(scope["non_goals"], [{"index": 0, "text": "Партнёрский API", "amendment": None},
                                              {"index": 1, "text": "Письма о возврате", "amendment": "AM-1-1"},
                                              {"index": 2, "text": "Пушкинская карта", "amendment": None}])
        self.assertEqual(scope["amendments"], [{"id": "AM-1-1", "at": "2026-11-07", "by": "kirill", "what": "Письма шлём", "removes_non_goals": [1]}])

    def test_draft_page_puts_scope_into_data(self):
        self.write_change()
        self.convert()

        self.assertEqual([entry["text"] for entry in self.page_data()["scope"]["non_goals"]], ["Партнёрский API", "Письма о возврате", "Пушкинская карта"])

    def test_draft_page_without_scope_file_has_null_scope(self):
        self.convert()
        (self.pack / "scope.json").unlink()

        self.assertIsNone(self.page_data()["scope"])

    def test_amendment_with_owner_round_and_same_what_passes(self):
        self.write_change([self.amendment(what="Шлём письмо\n о частичном возврате")])
        self.owner_round()

        self.assertEqual(self.messages(validate.check_draft(self.draft, self.pack)), [])

    def test_amendment_with_round_without_owner_item_is_an_error(self):
        self.write_change([self.amendment(round=2)])
        self.owner_round(what="Другое")
        rounds.create_round(self.pack, [{"id": "task:1", "note": "Шлём письмо о частичном возврате"}], self.head, kind="question")

        errors = validate.check_draft(self.draft, self.pack).errors

        self.assertIn("change.yaml:AM-1-1: поправка AM-1-1 без решения владельца в раунде 2", errors)

    def test_amendment_removing_more_than_owner_removed_is_an_error(self):
        self.write_change([self.amendment(removes_non_goals=[1, 2])])
        self.owner_round()

        self.assertIn("change.yaml:AM-1-1: снимает пункты [2], а владелец в раунде 1 снял [1]", validate.check_draft(self.draft, self.pack).errors)

    def test_amendment_without_round_is_a_warning(self):
        self.write_change([{key: value for key, value in self.amendment(by="kirill").items() if key != "round"}])

        report = validate.check_draft(self.draft)

        self.assertEqual(report.errors, [])
        self.assertIn("change.yaml:AM-1-1: поправка без раунда: проверь, что её вписал владелец", report.warnings)

    def test_amendment_with_unknown_index_missing_fields_or_repeated_id_is_an_error(self):
        self.write_change([self.amendment(removes_non_goals=[3]), {"id": "AM-1-1", "removes_non_goals": [0]}])

        errors = validate.check_draft(self.draft).errors

        self.assertIn("change.yaml:AM-1-1: removes_non_goals: [3], ожидаются индексы non_goals от 0 до 2", errors)
        self.assertIn("change.yaml:AM-1-1: нет полей at, what", errors)
        self.assertIn("change.yaml:AM-1-1: id AM-1-1 уже есть в amendments", errors)

    def test_draft_without_pack_skips_round_check(self):
        self.write_change([self.amendment(round=9)])

        self.assertEqual(self.messages(validate.check_draft(self.draft)), [])

    def test_non_goals_without_amendments_give_no_messages(self):
        self.write_change()

        self.assertNotIn("change.yaml", " ".join(self.messages(validate.check_draft(self.draft))))

    def test_draft_pack_refuses_amendment_without_owner_round(self):
        self.write_change([self.amendment()])

        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = draft_pack.main(["--draft", str(self.draft), "--out", str(self.pack), "--head", self.head])

        self.assertEqual(code, 1)
        self.assertIn("поправка AM-1-1 без решения владельца в раунде 1", out.getvalue())

    def test_draft_page_check_finds_amendment_without_owner_round(self):
        self.write_change([self.amendment()])
        self.owner_round()
        self.convert()
        (self.pack / "rounds" / "1-request.json").unlink()

        errors = validate.validate(self.root, self.pack, "HEAD", self.head, draft=True).errors

        self.assertIn("change.yaml:AM-1-1: поправка AM-1-1 без решения владельца в раунде 1", errors)


class ApproveTests(DraftFixture):

    def setUp(self):
        super().setUp()
        self.convert()

    def sign(self, verdicts, previous=()):
        rounds.write_json(self.pack / "verdicts.json", verdicts)
        entries, skipped, _ = approvals.build(self.pack, approvals.load_draft(self.draft), "kirill", previous, NOW)
        return {entry["id"]: entry for entry in entries}, skipped

    def decision(self, verdict):
        return self.sign({"D-1-1": verdict})[0].get("D-1-1")

    def test_scenario_verdicts_become_approved_or_rejected_and_question_is_not_signed(self):
        signed, _ = self.sign({"S-1-1": {"v": "ok", "choice": "ok", "note": ""},
                               "S-1-2": {"v": "bad", "choice": "bad", "note": "не 403, а 401"},
                               "A-1-1": {"v": "ask", "choice": "ask", "note": "откуда?"}})

        self.assertEqual(signed["S-1-1"], {"id": "S-1-1", "hash": approvals.item_hash("scenario", approvals.load_draft(self.draft)["scenario"][0]),
                                           "by": "kirill", "at": "2026-11-04T12:30", "verdict": "approved"})
        self.assertEqual((signed["S-1-2"]["verdict"], signed["S-1-2"]["note"]), ("rejected", "не 403, а 401"))
        self.assertNotIn("A-1-1", signed)

    def test_group_verdict_on_guard_is_approved_via_group(self):
        signed, _ = self.sign({"S-1-2": {"v": "ok", "choice": "group", "choiceText": "текущее поведение сохраняется", "note": "", "clarify": False}})

        self.assertEqual((signed["S-1-2"]["verdict"], signed["S-1-2"]["chosen_via"]), ("approved", "group"))
        self.assertNotIn("note", signed["S-1-2"])

    def test_group_verdict_on_scenario_that_is_no_longer_guard_is_skipped(self):
        signed, skipped = self.sign({"S-1-1": {"v": "ok", "choice": "group", "choiceText": "текущее поведение сохраняется", "note": ""}})

        self.assertNotIn("S-1-1", signed)
        self.assertEqual(skipped, ["S-1-1: групповая подпись «Что не ломаем», а пункт больше не guard — подпиши заново"])

    def test_accepted_answer_on_scenario_question_or_error_awaits_new_signature(self):
        accepted = {"round": 2, "v": "accept", "note": ""}
        signed, _ = self.sign({"S-1-1": {"v": "ask", "choice": "ask", "note": "почему 200?", "sent": 2, "reply": accepted},
                               "A-1-1": {"v": "bad", "choice": "bad", "note": "не сразу", "sent": 2, "reply": accepted}})

        self.assertEqual(signed, {})

    def test_accepted_answer_on_decision_choice_stays_signed(self):
        signed = self.decision({"v": "bad", "choice": "opt0", "note": "", "sent": 1, "reply": {"round": 1, "v": "accept", "note": ""}})

        self.assertEqual((signed["chosen"], signed["chosen_via"]), ("a", "manual"))

    def test_signature_after_accepted_answer_drops_old_note_and_is_marked_rechosen(self):
        signed, _ = self.sign({"S-1-1": {"v": "ok", "choice": "ok", "choiceText": "Верно", "note": "почему 200?", "clarify": False,
                                         "history": [{"round": 2, "v": "ask", "choice": "ask", "choiceText": "Вопрос", "note": "почему 200?",
                                                      "sent": 2, "reply": {"round": 2, "v": "accept", "note": ""}}]}})

        self.assertEqual((signed["S-1-1"]["verdict"], signed["S-1-1"]["rechosen"]), ("approved", True))
        self.assertNotIn("note", signed["S-1-1"])

    def test_confirmation_from_fixed_block_is_approved_via_fixed_and_marked_rechosen(self):
        signed, _ = self.sign({"S-1-1": {"v": "ok", "choice": "ok", "choiceText": "Верно", "note": "", "clarify": False, "via": "fixed",
                                         "history": [{"round": 2, "v": "bad", "choice": "bad", "choiceText": "Ошибка", "note": "не 403, а 401", "sent": 2}]}})

        self.assertEqual((signed["S-1-1"]["verdict"], signed["S-1-1"]["chosen_via"], signed["S-1-1"]["rechosen"]), ("approved", "fixed", True))
        self.assertNotIn("note", signed["S-1-1"])

    def test_new_note_after_accepted_answer_is_signed(self):
        signed, _ = self.sign({"S-1-1": {"v": "ok", "choice": "ok", "choiceText": "Верно", "note": "проверить на стенде", "clarify": False,
                                         "history": [{"round": 2, "v": "ask", "choice": "ask", "choiceText": "Вопрос", "note": "почему 200?",
                                                      "sent": 2, "reply": {"round": 2, "v": "accept", "note": ""}}]}})

        self.assertEqual(signed["S-1-1"]["note"], "проверить на стенде")

    def test_approve_lists_unsigned_items_and_ungrouped_scenarios(self):
        rounds.write_json(self.pack / "verdicts.json", {"S-1-1": {"v": "ok", "choice": "group", "note": ""}, "D-1-1": {"v": "ok", "choice": "keep"}})
        output = io.StringIO()

        with contextlib.redirect_stdout(output):
            approvals.main(["--pack", str(self.pack), "--draft", str(self.draft), "--by", "kirill", "--out", str(self.root / "approvals.yaml")])

        self.assertIn("Без подписи (3): S-1-1, S-1-2, A-1-1", output.getvalue())
        self.assertIn("Групповая подпись снята, пункт не guard (1): S-1-1", output.getvalue())

    def test_approve_lists_forks_where_owner_chose_other_than_implemented(self):
        self.write_draft([{**DECISIONS[0], "raised": "implementation", "implemented": "a", "cause": "Refund.scala:142"}, {**{**DECISIONS[0], "raised": "implementation", "implemented": "a", "cause": "Refund.scala:142"}, "id": "D-1-2"}, {**{**DECISIONS[0], "raised": "implementation", "implemented": "a", "cause": "Refund.scala:142"}, "id": "D-1-3"}], ASSUMPTIONS)
        self.convert()
        rounds.write_json(self.pack / "verdicts.json", {"D-1-1": {"v": "ok", "choice": "opt0", "note": ""},
                                                        "D-1-2": {"v": "bad", "choice": "opt1", "note": ""},
                                                        "D-1-3": {"v": "bad", "choice": "own", "note": "503"}})
        output = io.StringIO()

        with contextlib.redirect_stdout(output):
            approvals.main(["--pack", str(self.pack), "--draft", str(self.draft), "--by", "kirill", "--out", str(self.root / "approvals.yaml")])

        self.assertIn("Выбрано не реализованное (2): D-1-2 (реализовано a, выбрано b), D-1-3 (реализовано a, выбрано own)", output.getvalue())

    def test_approve_without_rework_does_not_print_rework_list(self):
        rounds.write_json(self.pack / "verdicts.json", {"D-1-1": {"v": "ok", "choice": "opt0", "note": ""}})
        output = io.StringIO()

        with contextlib.redirect_stdout(output):
            approvals.main(["--pack", str(self.pack), "--draft", str(self.draft), "--by", "kirill", "--out", str(self.root / "approvals.yaml")])

        self.assertNotIn("Выбрано не реализованное", output.getvalue())

    def test_own_scenario_verdict_has_no_chosen_via(self):
        signed, _ = self.sign({"S-1-2": {"v": "ok", "choice": "ok", "note": ""}})

        self.assertNotIn("chosen_via", signed["S-1-2"])

    def test_rechosen_decision_is_signed_with_new_choice_and_marked_rechosen(self):
        signed = self.decision({"v": "ok", "choice": "opt1", "choiceText": "b", "note": "",
                                "history": [{"round": 1, "v": "bad", "choice": "opt0", "choiceText": "a", "note": "", "sent": 1}]})

        self.assertEqual((signed["chosen"], signed["rechosen"]), ("b", True))

    def test_decision_without_history_is_not_marked_rechosen(self):
        self.assertNotIn("rechosen", self.decision({"v": "ok", "choice": "opt1", "note": ""}))

    def test_keep_means_recommended_option(self):
        signed = self.decision({"v": "ok", "choice": "keep", "note": ""})

        self.assertEqual((signed["chosen"], signed["chosen_via"]), ("b", "recommendation"))

    def test_accepted_recommendation_keeps_owner_comment(self):
        signed = self.decision({"v": "ok", "choice": "keep", "note": "  только для кассы UCS  "})

        self.assertEqual((signed["chosen"], signed["chosen_via"], signed["note"]), ("b", "recommendation", "только для кассы UCS"))

    def test_empty_comment_on_accepted_recommendation_is_omitted(self):
        for choice in ("keep", "opt1"):
            with self.subTest(choice=choice):
                self.assertNotIn("note", self.decision({"v": "ok", "choice": choice, "note": ""}))

    def test_alternative_maps_to_option_id_skipping_recommendation(self):
        signed = self.decision({"v": "bad", "choice": "alt1", "choiceText": "всегда — касса может отказать", "note": "так проще"})

        self.assertEqual((signed["chosen"], signed["chosen_via"], signed["note"]), ("c", "manual", "так проще"))

    def test_recommended_option_button_is_signed_as_recommendation(self):
        signed = self.decision({"v": "ok", "choice": "opt1", "note": "согласен"})

        self.assertEqual((signed["chosen"], signed["chosen_via"], signed["note"]), ("b", "recommendation", "согласен"))

    def test_other_option_button_is_signed_as_manual_choice(self):
        signed = self.decision({"v": "bad", "choice": "opt0", "note": "касса надёжнее"})

        self.assertEqual((signed["chosen"], signed["chosen_via"], signed["note"]), ("a", "manual", "касса надёжнее"))

    def test_option_button_beyond_draft_options_is_an_error(self):
        with self.assertRaisesRegex(ValueError, "варианта opt3 нет в черновике"):
            self.decision({"v": "bad", "choice": "opt3"})

    def test_own_decision_keeps_owner_text(self):
        signed = self.decision({"v": "bad", "choice": "own", "note": "до начала сеанса"})

        self.assertEqual((signed["chosen"], signed["own"], signed["chosen_via"]), ("own", "до начала сеанса", "manual"))

    def test_ask_is_not_a_signature(self):
        self.assertIsNone(self.decision({"v": "ask", "choice": "ask", "note": "почему b?"}))

    def test_hash_ignores_line_folding_and_follows_text(self):
        scenario = approvals.load_draft(self.draft)["scenario"][0]
        folded = {**scenario, "when": "админ вызывает возврат\n"}
        changed = {**scenario, "then": "ответ 202"}

        self.assertEqual(approvals.item_hash("scenario", folded), approvals.item_hash("scenario", scenario))
        self.assertNotEqual(approvals.item_hash("scenario", changed), approvals.item_hash("scenario", scenario))
        self.assertRegex(approvals.item_hash("scenario", scenario), r"^[0-9a-f]{12}$")

    def test_item_changed_after_pack_is_not_signed(self):
        self.write_draft(DECISIONS, [{**ASSUMPTIONS[0], "assumption": "касса ничего не меняет"}])

        signed, skipped = self.sign({"A-1-1": {"v": "ok", "choice": "ok"}})

        self.assertEqual(signed, {})
        self.assertEqual(skipped, ["A-1-1: текст в черновике изменился после сборки пакета, пересобери draft-pack"])

    def test_rerun_rebuilds_file_and_keeps_time_of_unchanged_signatures(self):
        rounds.write_json(self.pack / "verdicts.json", {"S-1-1": {"v": "ok", "choice": "ok"}, "D-1-1": {"v": "ok", "choice": "keep"}})
        out = self.root / "approvals.yaml"
        args = ["--pack", str(self.pack), "--draft", str(self.draft), "--by", "kirill", "--out", str(out)]
        approvals.main(args)
        first = out.read_text()
        rounds.write_json(self.pack / "verdicts.json", {"S-1-1": {"v": "ok", "choice": "ok"}})

        approvals.main(args)
        approvals.main(args)

        self.assertEqual([entry["id"] for entry in yaml.safe_load(out.read_text())], ["S-1-1"])
        self.assertEqual(yaml.safe_load(out.read_text())[0], yaml.safe_load(first)[0])

    def approve(self, *flags):
        out = self.root / "approvals.yaml"
        with contextlib.redirect_stdout(io.StringIO()) as output:
            approvals.main(["--pack", str(self.pack), "--draft", str(self.draft), "--by", "kirill", "--out", str(out), *flags])
        return yaml.safe_load(out.read_text()), output.getvalue()

    def previous_signatures(self):
        old = [{"id": "A-1-1", "hash": "aaaaaaaaaaaa", "by": "anna", "at": "2026-11-01T10:00", "verdict": "approved"},
               {"id": "S-1-2", "hash": "bbbbbbbbbbbb", "by": "anna", "at": "2026-11-01T10:00", "verdict": "approved"},
               {"id": "S-1-1", "hash": "cccccccccccc", "by": "anna", "at": "2026-11-01T10:00", "verdict": "rejected"}]
        (self.root / "approvals.yaml").write_text(yaml.safe_dump(old, allow_unicode=True))
        return old

    def pack_only(self, *ids):
        for name in ("claims.json", "decisions.json", "assumptions.json"):
            data = json.loads((self.pack / name).read_text())
            rounds.write_json(self.pack / name, {**data, "items": [item for item in data["items"] if item["id"] in ids]})

    def test_verification_request_in_standalone_pack_preserves_an_existing_signature_verbatim(self):
        self.pack_only("A-1-1")
        signed, _ = self.sign({"A-1-1": {"v": "ok", "choice": "ok"}})
        old = {**signed["A-1-1"], "by": "anna"}
        (self.root / "approvals.yaml").write_text(yaml.safe_dump([old]))
        rounds.write_json(self.pack / "verdicts.json", {"A-1-1": {"v": "ok", "choice": "verify", "hash": old["hash"]}})
        saved, _ = self.approve()
        self.assertEqual(saved, [old])

    def test_bad_rating_cannot_record_risk_acceptance(self):
        signed, _ = self.sign({"A-1-1": {"v": "bad", "choice": "risk"}})
        self.assertNotIn("A-1-1", signed)

    def test_approve_merges_pack_signatures_into_existing_file_in_draft_order(self):
        old = self.previous_signatures()
        self.pack_only("S-1-1", "D-1-1")
        rounds.write_json(self.pack / "verdicts.json", {"S-1-1": {"v": "ok", "choice": "ok"}, "D-1-1": {"v": "ok", "choice": "keep"}})

        signed, output = self.approve()

        self.assertEqual([entry["id"] for entry in signed], ["S-1-1", "S-1-2", "D-1-1", "A-1-1"])
        self.assertEqual((signed[1], signed[3]), (old[1], old[0]))
        self.assertEqual((signed[0]["verdict"], signed[0]["by"], signed[2]["chosen"]), ("approved", "kirill", "b"))
        self.assertIn("сохранено прежних: 2, обновлено: 1, добавлено: 1", output)

    def test_packed_item_without_new_signature_loses_old_one(self):
        self.previous_signatures()
        self.pack_only("S-1-1")
        rounds.write_json(self.pack / "verdicts.json", {"S-1-1": {"v": "ask", "choice": "ask", "note": "почему 200?"}})

        signed, output = self.approve()

        self.assertEqual([entry["id"] for entry in signed], ["S-1-2", "A-1-1"])
        self.assertIn("Подпись снята, в пакете нет оценки (1): S-1-1", output)

    def test_replace_rewrites_file_with_pack_signatures_only(self):
        self.previous_signatures()
        self.pack_only("D-1-1")
        rounds.write_json(self.pack / "verdicts.json", {"D-1-1": {"v": "ok", "choice": "keep"}})

        signed, output = self.approve("--replace")

        self.assertEqual([entry["id"] for entry in signed], ["D-1-1"])
        self.assertNotIn("сохранено прежних", output)

    def test_clarify_makes_provisional_signature_with_question_instead_of_note(self):
        signed = self.decision({"v": "ok", "choice": "keep", "note": "можно ли после сеанса?", "clarify": True})

        self.assertEqual((signed["chosen"], signed["provisional"], signed["question"]), ("b", True, "можно ли после сеанса?"))
        self.assertNotIn("note", signed)

    def test_own_decision_ignores_clarify(self):
        signed = self.decision({"v": "bad", "choice": "own", "note": "до начала сеанса", "clarify": True})

        self.assertNotIn("provisional", signed)


class QuestionsTests(DraftFixture):

    def setUp(self):
        super().setUp()
        self.convert()

    def approve(self, verdicts):
        rounds.write_json(self.pack / "verdicts.json", verdicts)
        approvals.main(["--pack", str(self.pack), "--draft", str(self.draft), "--by", "kirill"])

    def test_provisional_signatures_become_questions_with_chosen_option(self):
        self.approve({"S-1-1": {"v": "ok", "choice": "ok", "note": "200 или 204?", "clarify": True},
                      "S-1-2": {"v": "ok", "choice": "ok", "note": "пусть так"},
                      "D-1-1": {"v": "ok", "choice": "keep", "note": "пять минут хватит?", "clarify": True}})
        out = self.root / "questions.md"

        questions.main(["--draft", str(self.draft), "--out", str(out)])

        self.assertEqual(out.read_text(), "# Вопросы продукту: KO-1 — Админ возвращает продажу\n\n"
                                          "- **S-1-1 Админ возвращает продажу** — выбрано: approved; вопрос: 200 или 204?\n"
                                          "- **D-1-1 Граница возврата** — выбрано: b: пять минут; вопрос: пять минут хватит?\n")

    def test_without_provisional_signatures_there_are_no_questions(self):
        self.approve({"S-1-1": {"v": "ok", "choice": "ok"}})
        out = self.root / "questions.md"

        questions.main(["--draft", str(self.draft), "--out", str(out)])

        self.assertFalse(out.exists())


class GuardHookTests(unittest.TestCase):

    def run_guard(self, tool, path):
        event = {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": {"file_path": path}}
        result = subprocess.run([sys.executable, str(GUARD)], input=json.dumps(event), capture_output=True, text=True)
        return result.returncode, json.loads(result.stdout) if result.stdout.strip() else None

    def test_write_to_approvals_is_denied(self):
        code, output = self.run_guard("Edit", "/repo/spec/changes/KO-1/approvals.yaml")

        self.assertEqual(code, 0)
        self.assertEqual(output["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("sayso approve", output["hookSpecificOutput"]["permissionDecisionReason"])

    def test_write_to_pins_is_denied(self):
        _, output = self.run_guard("Write", "/repo/spec/changes/KO-1/pins.yaml")

        self.assertIn("sayso pin-approve", output["hookSpecificOutput"]["permissionDecisionReason"])

    def test_write_to_waivers_is_denied(self):
        _, output = self.run_guard("MultiEdit", "/repo/spec/changes/KO-1/waivers.yaml")

        self.assertEqual(output["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("только владелец", output["hookSpecificOutput"]["permissionDecisionReason"])

    def test_write_to_verdicts_is_denied(self):
        _, output = self.run_guard("Write", "/repo/local/review-pack/ko-1/verdicts.json")

        self.assertEqual(output["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("AskUserQuestion", output["hookSpecificOutput"]["permissionDecisionReason"])

    def test_other_files_pass(self):
        self.assertEqual(self.run_guard("Write", "/repo/spec/changes/KO-1/scenarios.yaml"), (0, None))

    def run_change(self, cwd, tool_input, home=None):
        event = {"hook_event_name": "PreToolUse", "tool_name": "Edit", "cwd": str(cwd),
                 "tool_input": {"file_path": str(cwd / "spec/changes/KO-1/change.yaml"), **tool_input}}
        result = subprocess.run([sys.executable, str(GUARD)], input=json.dumps(event), capture_output=True, text=True,
                                env={**os.environ, "REVIEW_PACK_HOME": str(home or Path(cwd) / "no-home")})
        return json.loads(result.stdout) if result.stdout.strip() else None

    def test_amendment_in_change_without_owner_round_is_denied(self):
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            rounds.create_round(cwd / "local/review-pack/KO-1", [{"id": "task:1"}], "abc", kind="question")

            output = self.run_change(cwd, {"old_string": "amendments: []", "new_string": "amendments:\n  - id: AM-1-1\n    removes_non_goals: [1]"})

        self.assertEqual(output["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("пусть владелец снимет пункт на странице (Рамки)", output["hookSpecificOutput"]["permissionDecisionReason"])

    def test_amendment_in_change_with_owner_round_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            rounds.create_round(cwd / "local/review-pack/KO-1", [{"id": "scope:1", "what": "письма"}], "abc", kind="amendment")

            self.assertIsNone(self.run_change(cwd, {"content": "amendments:\n  - removes_non_goals: [1]\n"}))

    def test_amendment_with_owner_round_in_registered_pack_elsewhere_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            cwd, home = Path(tmp).resolve() / "repo", Path(tmp).resolve() / "home"
            home.mkdir()
            rounds.create_round(cwd / "local/sayso/KO-1", [{"id": "scope:1", "what": "письма"}], "abc", kind="amendment")
            (home / "packs.json").write_text(json.dumps({"KO-1": {"inputs": str(cwd / "local/sayso/KO-1")}}))

            self.assertIsNone(self.run_change(cwd, {"content": "amendments:\n  - removes_non_goals: [1]\n"}, home))

    def test_change_edit_without_amendment_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(self.run_change(Path(tmp), {"old_string": "goal: a", "new_string": "goal: b"}))
