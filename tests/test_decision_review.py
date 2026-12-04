import copy
import json
from pathlib import Path
import shutil
import subprocess
import sys
import unittest

import yaml

from sayso import approvals, page, task_pack
from test_task import DECISIONS, TaskFixture


class DecisionReviewTests(TaskFixture):

    def prepare_review(self, **signature):
        decisions = copy.deepcopy(DECISIONS)
        scenarios = approvals.load_draft(self.spec)["scenario"]
        scenarios[0]["requires"] = {"decision": "D-1-1", "option": "a"}
        scenarios[1]["requires"] = {"decision": "D-1-1", "option": "b"}
        decisions[0]["options"][0]["rewrites"] = []
        decisions[0]["options"][1]["rewrites"] = ["S-1-1"]
        (self.spec / "scenarios.yaml").write_text(yaml.safe_dump(scenarios, allow_unicode=True))
        (self.spec / "decisions.yaml").write_text(yaml.safe_dump(decisions, allow_unicode=True))
        self.git("add", "spec")
        self.git("commit", "-qm", "Record original decision")
        self.sign([self.signature("D-1-1", **({"chosen": "a"} | signature))])
        decisions[0]["options"][0]["text"] = "409 с пояснением"
        decisions[0]["options"][0]["consequence"] = "новое пояснение конфликта"
        decisions[0]["recommendation"] = "b"
        (self.spec / "decisions.yaml").write_text(yaml.safe_dump(decisions, allow_unicode=True))
        return decisions

    def test_previous_choice_and_effect_come_from_signed_version_not_current_option(self):
        self.prepare_review()

        item = self.build_task()["D-1-1"]

        self.assertEqual(item["section"], "resign")
        self.assertEqual(item["decision_review"]["previous"], {
            "choice": "a: 409", "consequence": "как параллельный", "by": "anna", "at": "2026-11-01T10:00", "available": True})
        self.assertEqual(item["decision_review"]["recommendation"], "b")
        self.assertEqual(item["decision_review"]["implemented"], "a")
        self.assertEqual(item["decision_review"]["options"][0]["title"], "409 с пояснением")

    def test_effects_by_option_keep_branch_and_explicit_rewrite_semantics(self):
        self.prepare_review()

        items = self.build_task()
        a, b = items["D-1-1"]["decision_review"]["options"]

        self.assertEqual([(s["id"], s["branch"], s["rewritten"]) for s in a["scenarios"]],
                         [("S-1-1", "selected", False), ("S-1-2", "other", False)])
        self.assertEqual([(s["id"], s["branch"], s["rewritten"]) for s in b["scenarios"]],
                         [("S-1-1", "other", True), ("S-1-2", "selected", False)])
        self.assertEqual(a["scenarios"][0]["then"], "ответ 200")
        self.assertTrue(items["D-1-1"]["queue"])
        self.assertFalse(items["S-1-1"]["queue"])
        self.assertEqual(items["S-1-1"]["queue_state"], "waits_decision")
        self.assertEqual(items["S-1-2"]["queue_state"], "waits_decision")

    def test_missing_history_does_not_relabel_current_option_as_previous_text(self):
        self.sign([{**self.signature("D-1-1", chosen="a"), "hash": "000000000000"}])

        previous = self.build_task()["D-1-1"]["decision_review"]["previous"]

        self.assertEqual(previous["choice"], "вариант a")
        self.assertFalse(previous["available"])
        self.assertNotIn("consequence", previous)

    def test_own_choice_keeps_owner_words_without_invented_consequence(self):
        self.prepare_review(chosen="own", own="Повторить запрос позже")

        previous = self.build_task()["D-1-1"]["decision_review"]["previous"]

        self.assertEqual(previous["choice"], "своё: Повторить запрос позже")
        self.assertEqual(previous["consequence"], "")

    def test_current_signed_decision_has_baseline_for_reopening_without_entering_queue(self):
        self.sign(self.closed_forks())

        item = self.build_task()["D-1-1"]

        self.assertEqual(item["decision_review"]["previous"]["choice"], "a: 409")
        self.assertTrue(item["decision_review"]["previous"]["available"])
        self.assertTrue(item["readonly"])
        self.assertFalse(item["queue"])

    def test_effects_include_reverse_links_rules_and_existing_fallback_without_mutating_input(self):
        source = copy.deepcopy(DECISIONS[0])
        decision = {**source, "claims": source["scenarios"]}
        scenarios = [{"id": "S-1-1", "then": "200"}, {"id": "S-1-2", "decisions": ["D-1-1"]},
                     {"id": "S-1-3", "rule": "D-1-1"}, {"id": "S-1-4"}]
        before = copy.deepcopy((decision, scenarios))

        result = task_pack.decision_review(decision, source, scenarios, {"chosen": "b"}, source)

        a, b = result["options"]
        self.assertEqual([s["id"] for s in a["scenarios"]], ["S-1-1", "S-1-2", "S-1-3"])
        self.assertFalse(any(s["rewritten"] for s in a["scenarios"]))
        self.assertEqual([s["id"] for s in b["scenarios"] if s["rewritten"]], ["S-1-1"])
        self.assertEqual((decision, scenarios), before)

    @unittest.skipUnless(shutil.which("node"), "нужен node")
    def test_pack_page_and_repeat_card_start_with_comparison_and_linked_option_effects(self):
        self.prepare_review()
        self.build_task()
        out = self.pack / "page.html"
        subprocess.run([sys.executable, "-m", "sayso.page", "--inputs", str(self.pack), "--head", self.head, "--title", "KO-1",
                        "--out", str(out)], cwd=self.root, capture_output=True, text=True, check=True)
        data = json.loads((self.pack / "data.json").read_text())
        decision = next(d for d in data["decisions"] if d["id"] == "D-1-1")
        template = out.read_text()
        review = template[template.index("function decisionReviewHtml"):template.index("function causePaneHtml")]
        diff = template[template.index("const opsHtml"):template.index("function rewriteMark")]
        card = template[template.index("function cardHtml"):template.index("/* навигация и ответы */")]
        script = f"""const e = {{ id: 'D-1-1', kind: 'decision', decision: {json.dumps(decision, ensure_ascii=False)} }};
const entryById = Object.fromEntries({json.dumps(data['items'], ensure_ascii=False)}.map(e => [e.id, e]));
const verdicts = {{}}, sourceOf = e => e.decision;
const esc = s => String(s ?? '').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;').replaceAll('"', '&quot;');
const idLink = id => `<button data-ref="${{esc(id)}}">${{esc(id)}}</button>`;
const dayMonth = d => d, DATA = {{ task: true }}, SCOPE = {{}};
const kindHot = () => false, kindLabel = () => 'развилка', retireBadge = chatBadge = () => '';
const titleBlockHtml = () => '<h1>Полный заголовок</h1>', pinMode = () => false;
const unverifiedHtml = retireHtml = branchHtml = decisionFromHtml = relatedHtml = replacedHtml = threadHtml = rechoiceHtml = resignHtml = ruleHtml = noteHtml = pinMoreHtml = () => '';
const fullTextHtml = () => 'Полный подписываемый текст', optionButtons = () => 'Кнопки ответа';
const smallEdit = () => false, filter = {{}}, optionsOf = () => [], canClarify = () => false, codeShown = false;
{diff}
{review}
{card}
const before = JSON.stringify(e);
const repeated = cardHtml(e, []);
const unchanged = before === JSON.stringify(e) && Object.keys(verdicts).length === 0;
e.decision.section = 'signed';
const ordinary = decisionReviewHtml(e);
verdicts[e.id] = {{ reopened: true }};
const reopened = decisionReviewHtml(e);
e.decision.section = 'resign';
e.decision.decision_review.recommendation = null;
e.decision.decision_review.previous = {{ choice: 'вариант a', available: false }};
e.decision.decision_review.options[0].consequence = '<script>bad()</script>';
const missing = decisionReviewHtml(e);
console.log(JSON.stringify([repeated, ordinary, reopened, missing, unchanged]));"""
        repeated, ordinary, reopened, missing, unchanged = json.loads(subprocess.run(
            ["node", "-e", script], capture_output=True, text=True, check=True).stdout)

        self.assertLess(repeated.index("Что меняется в моём решении"), repeated.index("Полный заголовок"))
        self.assertIn("Было выбрано:</span> a: 409 — как параллельный", repeated)
        self.assertIn("Предлагается сейчас:</span> b: 503 — текст ошибки", repeated)
        self.assertIn("Что изменилось с подписи", repeated)
        self.assertIn('data-ref="S-1-2"', repeated)
        self.assertIn("Сейчас в спеке: Тогда ответ 403", repeated)
        self.assertIn("другая ветвь, вне очереди · потребует переписывания", repeated)
        self.assertIn("Полный подписываемый текст", repeated)
        self.assertEqual(ordinary, "")
        self.assertIn("Что меняется в моём решении", reopened)
        self.assertIn("Рекомендации нет", missing)
        self.assertIn("Подписанный текст не найден", missing)
        self.assertIn("&lt;script&gt;bad()&lt;/script&gt;", missing)
        self.assertNotIn("<script>bad()", missing)
        self.assertTrue(unchanged)
