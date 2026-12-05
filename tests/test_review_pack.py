import contextlib
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import io
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest

import yaml

from sayso import approvals, config, mutations, page, rounds, serve, validate
from sayso.adapters import scalatest as tests_index

SPEC_TEXT = '''class BarSpec extends BaseSpec {

  "Доставка в зал" should {
    "отклоняет место вне схемы" in new Context {
    }

    "когда ярусов нет" when {
      "не проверяет ярус" in {
      }
    }
  }

  "Самовывоз" should {
    "закрывает возврат сразу" in {
    }
  }
}
'''


MODULE_DIRS = ("gateway", "daemon")


class TestsIndexTests(unittest.TestCase):

    def test_collects_tests_with_context_fixture_and_nested_groups(self):
        tests = tests_index.index_spec(SPEC_TEXT, added={4})

        self.assertEqual(
            [(t["group"], t["name"], t["new"]) for t in tests],
            [
                ("Доставка в зал", "отклоняет место вне схемы", True),
                ("Доставка в зал / когда ярусов нет", "не проверяет ярус", False),
                ("Самовывоз", "закрывает возврат сразу", False),
            ],
        )


class MutationVerdictTests(unittest.TestCase):

    def test_failed_test_means_mutation_is_killed(self):
        log = "[info] - should отклоняет место *** FAILED ***\n[info] Tests: succeeded 4, failed 1, canceled 0\n"

        self.assertEqual(tests_index.verdict(log), {"status": "killed", "failed": 1, "passed": 4})

    def test_all_passing_tests_mean_mutation_survived(self):
        log = "[info] Tests: succeeded 12, failed 0, canceled 0\n[info] Tests: succeeded 3, failed 0, canceled 0\n"

        self.assertEqual(tests_index.verdict(log), {"status": "survived", "failed": 0, "passed": 15})

    def test_compile_error_is_not_counted_as_caught(self):
        log = "[error] /repo/app/Foo.scala:10:5: type mismatch\n[error] (Compile / compileIncremental) Compilation failed\n"

        self.assertEqual(tests_index.verdict(log, 1)["status"], "broken")

    def test_missing_test_run_is_reported_separately(self):
        self.assertEqual(tests_index.verdict("[info] No tests to run for Test / testOnly\n")["status"], "no-tests")

    def test_failed_tests_before_server_disconnect_mean_killed_but_incomplete(self):
        log = ("[info] No tests to run for common / Test / testOnly\n"
               "[info] - should S-1 возвращает бар *** FAILED *** (27 milliseconds)\n"
               "[info] - should S-2 отменяет заказ (12 milliseconds)\n"
               "[info] - should S-3 оставляет флоу *** FAILED *** (11 milliseconds)\n"
               "[error] sbt server disconnected\n")

        self.assertEqual(tests_index.verdict(log, 1, "front-api"),
                         {"status": "killed", "failed": 2, "passed": 1, "incomplete": True})

    def test_server_disconnect_without_failures_is_broken_not_no_tests(self):
        log = "[info] No tests to run for common / Test / testOnly\n[info] - should S-2 отменяет заказ\n[error] sbt server disconnected\n"

        self.assertEqual(tests_index.verdict(log, 1, "front-api"),
                         {"status": "broken", "failed": 0, "passed": 0, "reason": "sbt server disconnected"})

    def test_nonzero_exit_without_summary_is_broken(self):
        log = "[info] No tests to run for common / Test / testOnly\n"

        self.assertEqual(tests_index.verdict(log, 137, "front-api")["reason"], "код завершения 137")

    def test_no_tests_only_when_planned_module_has_none(self):
        log = "[info] No tests to run for common / Test / testOnly\n[info] No tests to run for front-api / Test / testOnly\n"

        self.assertEqual(tests_index.verdict(log, 0, "front-api")["status"], "no-tests")

    def test_zero_tests_in_summary_mean_no_tests(self):
        self.assertEqual(tests_index.verdict("[info] Tests: succeeded 0, failed 0, canceled 0\n")["status"], "no-tests")

    def test_incomplete_and_broken_runs_are_described_in_output(self):
        self.assertEqual(mutations.describe({"status": "killed", "incomplete": True}), "killed, прогон оборван")
        self.assertEqual(mutations.describe({"status": "broken", "reason": "sbt server disconnected"}),
                         "broken: sbt server disconnected")


class MutationApplyTests(unittest.TestCase):

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        (self.root / "Service.kt").write_text("now.isBefore(deadline)\nnow.isBefore(deadline)\n")

    def tearDown(self):
        self.directory.cleanup()

    def test_replaces_only_requested_occurrence_and_returns_original(self):
        mutation = {"id": "m1", "file": "Service.kt", "old": "now.isBefore(deadline)", "new": "true", "occurrence": 2}

        original = mutations.apply(self.root, mutation)

        self.assertEqual((self.root / "Service.kt").read_text(), "now.isBefore(deadline)\ntrue\n")
        self.assertEqual(original, "now.isBefore(deadline)\nnow.isBefore(deadline)\n")

    def test_fails_loudly_when_fragment_is_absent(self):
        mutation = {"id": "m2", "file": "Service.kt", "old": "filterNot(_.hasBarDelivery)", "new": ""}

        with self.assertRaisesRegex(ValueError, "m2"):
            mutations.apply(self.root, mutation)


class MutationCommandTests(unittest.TestCase):

    def test_command_template_gets_module_and_tests_of_mutation(self):
        mutation = {"module": "front-api", "tests": ["a.ASpec", "b.BSpec"]}

        self.assertEqual(mutations.test_command('runner "{module}/only {tests}"', mutation), 'runner "front-api/only a.ASpec b.BSpec"')

    def test_killers_are_names_of_failed_tests(self):
        log = "[info] - should отклоняет место *** FAILED ***\n[info] - принимает место\n"

        self.assertEqual(tests_index.killers(log), ["отклоняет место"])


class ConfigTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_missing_default_config_gives_defaults_but_missing_explicit_one_fails(self):
        self.assertEqual(config.load(None, self.root), config.DEFAULTS)
        with self.assertRaises(FileNotFoundError):
            config.load(self.root / "nope.yaml", self.root)

    def test_project_values_override_defaults_and_unknown_keys_are_rejected(self):
        (self.root / "spec").mkdir()
        (self.root / "spec" / "config.yaml").write_text("test_index: scalatest\nmodule_dirs: [gateway]\n")

        settings = config.load(None, self.root)

        self.assertEqual((settings["test_index"], settings["module_dirs"], settings["browse_url"]), ("scalatest", ["gateway"], ""))
        (self.root / "spec" / "config.yaml").write_text("test_comand: x\n")
        with self.assertRaises(ValueError):
            config.load(None, self.root)

    def test_validate_takes_test_paths_from_adapter(self):
        self.assertIs(validate.test_path({"test_index": "scalatest"}), tests_index.TEST_PATH)
        self.assertIs(validate.test_path({"test_index": None}), validate.DEFAULT_TEST_PATH)


class PageHunksTests(unittest.TestCase):

    DIFF = (
        "diff --git a/app/A.kt b/app/A.kt\n"
        "--- a/app/A.kt\n+++ b/app/A.kt\n"
        "@@ -10,2 +10,3 @@ object A\n line\n+added\n line\n"
        "@@ -50,1 +51,2 @@ object A\n-old\n+new\n+more\n"
    )

    def test_marks_only_added_lines_in_new_file_numbering(self):
        added = page.added_lines(page.parse_hunks(self.DIFF))

        self.assertEqual(added["app/A.kt"], {11, 51, 52})

    def test_excerpt_shows_window_around_line_and_marks_added(self):
        source = "\n".join(f"line {n}" for n in range(1, 101))

        result = page.excerpt("app/A.kt:51", lambda path: source, {"app/A.kt": {51, 52}})

        numbers = [n for n, _, _ in result["lines"]]
        self.assertEqual((numbers[0], numbers[-1]), (51 - page.EXCERPT_BEFORE, 51 + page.EXCERPT_AFTER))
        self.assertEqual([n for n, _, add in result["lines"] if add], [51, 52])

    def test_excerpt_without_line_shows_file_start(self):
        source = "\n".join(f"line {n}" for n in range(1, 101))

        result = page.excerpt("app/A.kt", lambda path: source, {})

        self.assertTrue(result["whole"])
        self.assertEqual(result["focus"], [0, 0])
        self.assertEqual([n for n, _, _ in result["lines"]], list(range(1, page.EXCERPT_MAX + 1)))

    def test_excerpt_of_missing_file_is_marked_missing(self):
        result = page.excerpt("app/A.kt:5", lambda path: None, {})

        self.assertEqual((result["lines"], result["missing"]), ([], True))


class PageQueueTests(unittest.TestCase):

    @staticmethod
    def claim(claim_id, risk, level):
        return {"id": claim_id, "flow": "f1", "claim": claim_id, "risk": risk,
                "evidence": {"level": level}, "code": ["gateway/front_api/app/A.kt:1"]}

    def test_survived_mutation_and_contradicted_assumption_lead_the_queue(self):
        claims = [self.claim("c1", "high", "unit-test"), self.claim("c2", "high", "none"), self.claim("c3", "low", "unit-test")]
        assumptions = [{"id": "a1", "assumption": "a1", "status": "contradicted", "severity": "low",
                        "code": ["gateway/vendor_adapter/app/B.kt:5"]}]
        mutations_ = [{"id": "m1", "claim": "c1", "file": "x", "status": "survived", "claims": ["c3"]}]

        items = page.build_items(claims, assumptions, mutations_, {})

        self.assertEqual([item["id"] for item in items], ["a1", "c3", "c2", "c1"])

    def test_draft_ranks_scenarios_by_risk_only(self):
        claims = [self.claim("c1", "high", "unit-test"), self.claim("c2", "high", "none"), self.claim("c3", "medium", "none")]

        items = page.build_items(claims, [], [], {}, draft=True)

        self.assertEqual({item["id"]: item["rank"] for item in items}, {"c1": 1, "c2": 1, "c3": 3})

    def test_items_carry_short_title_when_cartographer_gave_one(self):
        claim = {**self.claim("c1", "low", "unit-test"), "title": "Короткое название"}

        items = page.build_items([claim], [{"id": "a1", "assumption": "длинно", "status": "confirmed", "code": []}], [], {})

        self.assertEqual({item["id"]: item["title"] for item in items}, {"c1": "Короткое название", "a1": None})

    def test_unlinked_mutation_becomes_own_item_with_flows_by_file(self):
        mutations_ = [{"id": "m1", "claim": "rule", "file": "daemon/worker/app/W.kt", "status": "killed"}]

        items = page.build_items([], [], mutations_, {"daemon/worker/app/W.kt": ["f7"]}, MODULE_DIRS)

        self.assertEqual((items[0]["kind"], items[0]["flows"], items[0]["modules"]), ("mutation", ["f7"], ["worker"]))

    def test_decision_takes_flows_from_linked_items_and_modules_from_code(self):
        items = [{"id": "c1", "flows": ["f2"]}, {"id": "a1", "flows": ["f7"]}]
        decisions = [{"id": "d1", "claims": ["c1"], "assumptions": ["a1"], "code": ["daemon/worker/app/W.kt:3"]},
                     {"id": "d2", "code": ["gateway/front_api/app/S.kt:9"]}]

        page.annotate_decisions(decisions, items, {"gateway/front_api/app/S.kt": ["f4"]}, MODULE_DIRS)

        self.assertEqual([(d["flows"], d["modules"]) for d in decisions],
                         [(["f2", "f7"], ["worker"]), (["f4"], ["front_api"])])

    def test_modules_follow_call_chain_order(self):
        items = [{"modules": ["base", "zeta"]}, {"modules": ["partner_api", "front_api"]}]

        self.assertEqual(page.order_modules(items, ["front_api", "partner_api", "base"]), ["front_api", "partner_api", "base", "zeta"])

    def test_weakened_files_follow_mutations_as_their_own_items(self):
        mutations_ = [{"id": "m1", "claim": "rule", "file": "daemon/worker/app/W.kt", "status": "killed"}]
        weakened = [{"file": "daemon/worker/test/WSpec.scala", "findings": [{"kind": "disabled", "name": "W / S-1", "line": 4}]},
                    {"file": "daemon/worker/test/OldSpec.scala", "findings": [{"kind": "removed-file"}]}]

        items = page.build_items([], [], mutations_, {"daemon/worker/test/WSpec.scala": ["f7"]}, MODULE_DIRS, weakened=weakened)

        self.assertEqual([(item["id"], item["kind"]) for item in items], [("m1", "mutation"), ("w1", "weakening"), ("w2", "weakening")])
        self.assertEqual((items[1]["flows"], items[1]["weakening"]["lines"]), (["f7"], ["выключен тест «W / S-1», строка 4"]))
        self.assertEqual((items[2]["code"], items[2]["weakening"]["lines"]), ([], ["файл удалён"]))

    def test_fully_explained_files_become_one_readonly_item_and_cards_keep_their_numbers(self):
        explained = {"kind": "removed-test", "name": "W / a", "explained": {"by": "moved", "why": "перенесён в b"}}
        weakened = [{"file": "daemon/worker/test/ASpec.scala", "findings": [explained]},
                    {"file": "daemon/worker/test/WSpec.scala", "findings": [{"kind": "disabled", "name": "W / S-1", "line": 4}, explained]}]

        items = page.build_items([], [], [], {}, MODULE_DIRS, weakened=weakened)

        self.assertEqual([(item["id"], item.get("readonly", False)) for item in items], [("w-auto", True), ("w2", False)])
        self.assertEqual((items[0]["title"], items[0]["weakening"]["explained"]),
                         ("Объяснено автоматически: 1", ["daemon/worker/test/ASpec.scala: удалён тест «W / a» — перенесён в b"]))
        self.assertEqual(items[1]["weakening"]["explained"], ["удалён тест «W / a» — перенесён в b"])

    @unittest.skipUnless(shutil.which("node"), "нужен node")
    def test_cards_show_mutation_class_under_status_and_open_and_explained_weakening_findings(self):
        template = (Path(page.__file__).parent / "templates" / "page_template.html").read_text()
        constants = template[template.index("const MCLASS"):template.index("const SOURCE")]
        source = template[template.index("function paragraphs(e)"):template.index("const paragraphHtml")]
        script = f"""const esc = s => String(s ?? ''), draftMode = () => false, sourceOf = e => e.claim || {{}}, causeOf = () => '', raisedText = () => '';
const EVIDENCE = {{}}, STATUS = {{}}, SOURCE = {{}};
{constants}
{source}
const mutation = {{ kind: "mutation", mutation: {{ status: "survived", class: "equivalent", why: "тот же ответ", old: "a", new: "b" }} }};
const verify = {{ kind: "claim", claim: {{ evidence: {{ level: "none" }}, triage: {{ class: "real" }} }} }};
const weak = {{ kind: "weakening", weakening: {{ lines: ["файл удалён", "удалён тест «S-1»"], explained: ["удалён тест «S-2» — переименован"] }} }};
const pin = pinParagraphs({{ tests: [], reds: [{{ how: "assert" }}], commits: [], mutations: [{{ old: "a", new: "b", status: "survived", class: "runner" }}] }}, "high");
console.log(JSON.stringify([...[mutation, verify, weak].map(e => paragraphs(e)), pin].map(list => list.map(p => [p.label, p.text, !!p.alarm]))));"""

        mutation, verify, weak, pin = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)

        self.assertEqual(mutation, [["Мутация выжила", "Ни один тест не упал: правило есть, теста на него нет.", False],
                                    ["Класс", "эквивалентная: тот же ответ", False]])
        self.assertIn(["Класс", "тест не защищает", True], verify)
        self.assertEqual(weak, [["Ослаблено", "файл удалён", False], ["Ослаблено", "удалён тест «S-1»", False],
                                ["Объяснено", "удалён тест «S-2» — переименован", False]])
        self.assertEqual(pin[-2:], [["Мутация", "a  →  b · выжила", False], ["Класс", "сбой прогона", False]])



class RoundsTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.inputs = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def respond(self, number, items):
        rounds.write_json(rounds.rounds_dir(self.inputs) / f"{number}-response.json", {"round": number, "items": items})

    def test_concurrent_writers_of_one_file_never_collide(self):
        path = self.inputs / "tour.json"
        errors = []

        def write(mark):
            for step in range(200):
                try:
                    rounds.write_json(path, {"by": mark, "step": step})
                except Exception as error:
                    errors.append(error)

        writers = [threading.Thread(target=write, args=(mark,)) for mark in "ab"]
        for writer in writers:
            writer.start()
        for writer in writers:
            writer.join()
        self.assertEqual(errors, [])
        self.assertEqual(json.loads(path.read_text())["step"], 199)
        self.assertEqual([item.name for item in self.inputs.iterdir()], ["tour.json"])

    def test_numbers_rounds_and_refuses_new_one_until_previous_is_answered(self):
        first = rounds.create_round(self.inputs, [{"id": "c1"}], "abc")

        with self.assertRaises(ValueError):
            rounds.create_round(self.inputs, [{"id": "c2"}], "abc")
        self.respond(first, [{"id": "c1", "status": "answered", "text": "так задумано"}])
        second = rounds.create_round(self.inputs, [{"id": "c2"}], "abc")

        self.assertEqual((first, second), (1, 2))
        self.assertEqual(rounds.pending_round(self.inputs)["round"], 2)

    def test_concurrent_questions_preserve_every_request(self):
        start = threading.Barrier(8)

        def question(index):
            start.wait(timeout=10)
            return rounds.create_round(self.inputs, [{"id": str(index)}], "abc", kind="question")

        with ThreadPoolExecutor(8) as pool:
            numbers = list(pool.map(question, range(8)))
        self.assertEqual(sorted(numbers), list(range(1, 9)))
        self.assertEqual({r["request"]["items"][0]["id"] for r in rounds.load_rounds(self.inputs)}, set(map(str, range(8))))

    def test_amendment_round_goes_out_while_batch_is_unanswered(self):
        rounds.create_round(self.inputs, [{"id": "c1"}], "abc")

        number = rounds.create_round(self.inputs, [{"id": "scope:4", "kind": "amendment", "index": 4, "what": "письма"}], "abc", kind="amendment")

        self.assertEqual((number, rounds.pending_round(self.inputs)["round"]), (2, 1))

    def test_worded_request_to_rechoose_signed_decision_needs_an_action_on_it(self):
        request = {"items": [{"id": "task:1"}]}
        items = {"D-1-9": {"id": "D-1-9", "readonly": True, "options": [{"id": "a"}, {"id": "b"}]}, "D-1-10": {"id": "D-1-10", "options": [{"id": "a"}]}}
        answer = lambda text, actions=(): {"items": [{"id": "task:1", "status": "needs-owner", "text": text, "actions": list(actions)}]}
        worded = "Порядок описан в D-1-3. Выберите, пожалуйста, D-1-9 заново, вариант a. И D-1-10 выберите заново."

        self.assertEqual(rounds.check_response(request, answer(worded), items),
                         ["task:1: просит словами выбрать заново подписанную D-1-9 — приложи действие choose или open на неё либо перепиши развилку"])
        self.assertEqual(rounds.check_response(request, answer(worded, [{"kind": "choose", "id": "D-1-9", "choice": "a"}]), items), [])
        self.assertEqual(rounds.check_response(request, answer("D-1-9 подписана вариантом b, менять не нужно."), items), [])

    def test_amend_action_is_checked_against_pack_scope(self):
        request = {"items": [{"id": "c1"}]}
        answer = lambda index: {"items": [{"id": "c1", "status": "answered", "text": "это вне рамок", "actions": [{"kind": "amend", "index": index}]}]}
        scope = {"non_goals": [{"index": 0, "text": "партнёры"}, {"index": 4, "text": "письма"}]}

        self.assertEqual(rounds.check_response(request, answer(4), {}, scope), [])
        self.assertEqual(rounds.check_response(request, answer(5), {}, scope), ["c1: действие amend на пункт рамок 5, а такого в scope.json пакета нет"])

    def test_implement_round_waits_for_every_open_round_and_carries_owner_note(self):
        rounds.create_round(self.inputs, [{"id": "task:1"}], "abc", kind="question")

        with self.assertRaisesRegex(ValueError, "идёт раунд 1"):
            rounds.create_round(self.inputs, [], "abc", kind="implement")
        self.respond(1, [{"id": "task:1", "status": "answered", "text": "да"}])
        number = rounds.create_round(self.inputs, [], "abc", kind="implement", note="без миграций")

        request = rounds.load_rounds(self.inputs)[1]["request"]
        self.assertEqual((number, request["kind"], request["items"], request["note"]), (2, "implement", [], "без миграций"))

    def chained_batch(self, status="fixed"):
        rounds.create_round(self.inputs, [{"id": "c1"}], "abc", then_implement={"note": "без миграций"})
        self.respond(1, [{"id": "c1", "status": status, "text": "сделал"}])

    def test_answer_needing_owner_does_not_start_work(self):
        self.chained_batch("needs-owner")

        self.assertIsNone(rounds.chain_implement(self.inputs))
        self.assertEqual(len(rounds.load_rounds(self.inputs)), 1)

    def test_chain_starts_work_once(self):
        self.chained_batch()
        rounds.write_json(self.inputs / "pack.json", {"head": "def"})

        first = rounds.chain_implement(self.inputs)
        self.respond(2, [])
        second = rounds.chain_implement(self.inputs)

        request = rounds.load_rounds(self.inputs)[1]["request"]
        self.assertEqual((first, second), ((1, 2), None))
        self.assertEqual((request["kind"], request["after"], request["note"], request["head"]), ("implement", 1, "без миграций", "def"))

    def test_chain_waits_while_another_round_is_open(self):
        self.chained_batch()
        rounds.create_round(self.inputs, [{"id": "task:1"}], "abc", kind="question")

        self.assertIsNone(rounds.chain_implement(self.inputs))
        self.respond(2, [{"id": "task:1", "status": "answered", "text": "да"}])
        self.assertEqual(rounds.chain_implement(self.inputs), (1, 3))

    def test_implement_answer_needs_report_note_and_no_items(self):
        request = {"kind": "implement", "items": [], "note": ""}
        report = {"status": "fixed", "note": "Коммиты abc1234: S-3 и S-5; D-2 ждёт выбора", "items": []}

        self.assertEqual(rounds.check_response(request, report), [])
        self.assertEqual(rounds.response_warnings(report), [])
        self.assertEqual(rounds.check_response(request, {"status": "fixed", "items": []}), ["раунд implement: нет note — отчёта о сделанном и оставшемся"])

    def test_refuses_empty_round(self):
        with self.assertRaises(ValueError):
            rounds.create_round(self.inputs, [], "abc", [])

    def test_round_may_carry_only_confirmed_items(self):
        number = rounds.create_round(self.inputs, [], "abc", [{"id": "d7", "choice": "keep"}])

        request = rounds.load_rounds(self.inputs)[0]["request"]
        self.assertEqual((number, request["items"], request["confirmed"]), (1, [], [{"id": "d7", "choice": "keep"}]))
        self.assertEqual(rounds.check_response(request, {"items": []}), [])

    def test_half_written_response_counts_as_missing(self):
        rounds.create_round(self.inputs, [{"id": "c1"}], "abc")
        (rounds.rounds_dir(self.inputs) / "1-response.json").write_text('{"round": 1, "items": [')

        self.assertIsNone(rounds.load_rounds(self.inputs)[0]["response"])
        self.assertEqual(rounds.pending_round(self.inputs)["round"], 1)

    def test_check_reports_missing_unknown_and_unproven_answers(self):
        request = {"items": [{"id": "c1"}, {"id": "d1"}]}
        response = {"items": [{"id": "d1", "status": "fixed", "text": "сделал"}, {"id": "x9", "status": "answered", "text": "?"}]}

        problems = rounds.check_response(request, response)

        self.assertEqual(problems, ["d1: исправлено, но не указан коммит", "x9: этого пункта нет в пачке", "c1: нет ответа"])

    def test_answer_listing_options_as_text_without_open_is_warned(self):
        text = "Нужно решить две развилки, ответь «по рекомендациям».\n1. Красное. Рекомендую обход.\n2. Нет права.\n   a) 409\n   b) как сейчас"
        response = {"items": [{"id": "task:7", "status": "needs-owner", "text": text}]}

        self.assertEqual(rounds.response_warnings(response), ["task:7: ответ перечисляет варианты текстом — заведи развилки и приложи действия open"])

    def test_answer_listing_options_with_open_on_decision_is_not_warned(self):
        text = "Развилки завёл, выбери на странице.\na) 409 (рекомендую)\nb) как сейчас"
        response = {"items": [{"id": "task:7", "status": "needs-owner", "text": text, "actions": [{"kind": "open", "id": "D-6169-40", "label": "Открыть D-6169-40"}]}]}

        self.assertEqual(rounds.response_warnings(response), [])

    def test_check_prints_warning_and_succeeds(self):
        rounds.create_round(self.inputs, [{"id": "task:7"}], "abc", kind="question")
        rounds.write_json(rounds.rounds_dir(self.inputs) / "1-response.json",
                          {"round": 1, "items": [{"id": "task:7", "status": "answered", "text": "Два пути:\na) оставить\nb) обходить"}]})

        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = rounds.main(["check", "--inputs", str(self.inputs), "--round", "1"])

        self.assertEqual(code, 0)
        self.assertEqual(out.getvalue().splitlines(), ["предупреждение: task:7: ответ перечисляет варианты текстом — заведи развилки и приложи действия open",
                                                       "Ответ на пачку 1 в порядке"])

    def test_check_accepts_complete_response(self):
        request = {"items": [{"id": "c1"}]}
        response = {"items": [{"id": "c1", "status": "fixed", "text": "сделал", "commits": ["abc"]}]}

        self.assertEqual(rounds.check_response(request, response), [])


class ClaimTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.inputs = Path(self.tmp.name)
        rounds.create_round(self.inputs, [{"id": "c1"}], "abc")

    def tearDown(self):
        self.tmp.cleanup()

    def test_only_first_session_takes_the_round(self):
        self.assertTrue(rounds.claim_round(self.inputs, 1, "feature/TASK-1", now=1000))
        self.assertFalse(rounds.claim_round(self.inputs, 1, "feature/TASK-2", now=1001))
        self.assertEqual(rounds.load_rounds(self.inputs)[0]["claim"]["by"], "feature/TASK-1")

    def test_stale_claim_can_be_taken_over(self):
        rounds.claim_round(self.inputs, 1, "feature/TASK-1", now=1000)

        self.assertTrue(rounds.claim_round(self.inputs, 1, "feature/TASK-2", now=1000 + rounds.CLAIM_TTL_SECONDS))
        self.assertEqual(rounds.load_rounds(self.inputs)[0]["claim"]["by"], "feature/TASK-2")

    def test_only_one_session_can_take_over_an_expired_claim(self):
        rounds.claim_round(self.inputs, 1, "old", now=1000)
        start = threading.Barrier(8)

        def claim(index):
            start.wait(timeout=10)
            return rounds.claim_round(self.inputs, 1, str(index), now=1000 + rounds.CLAIM_TTL_SECONDS)

        with ThreadPoolExecutor(8) as pool:
            self.assertEqual(list(pool.map(claim, range(8))).count(True), 1)

    def test_released_round_can_be_taken_again(self):
        rounds.claim_round(self.inputs, 1, "feature/TASK-1", now=1000)
        rounds.release_round(self.inputs, 1)

        self.assertTrue(rounds.claim_round(self.inputs, 1, "feature/TASK-2", now=1001))

    def test_old_owner_cannot_release_replacement_claim(self):
        rounds.claim_round(self.inputs, 1, "same owner", now=1000)
        previous = rounds.open_rounds(self.inputs)[0]["claim"]
        rounds.release_round(self.inputs, 1)
        rounds.claim_round(self.inputs, 1, "same owner", now=1000)
        replacement = rounds.open_rounds(self.inputs)[0]["claim"]

        self.assertFalse(rounds.release_round(self.inputs, 1, expected=previous))
        self.assertEqual(rounds.open_rounds(self.inputs)[0]["claim"], replacement)
        self.assertTrue(rounds.release_round(self.inputs, 1, expected=replacement))

    def test_old_claim_without_expiry_can_still_be_taken_over(self):
        rounds.write_json(rounds.rounds_dir(self.inputs) / "1-claim.json", {"by": "previous", "ts": 1000})

        self.assertFalse(rounds.claim_round(self.inputs, 1, "new", now=1001))
        self.assertTrue(rounds.claim_round(self.inputs, 1, "new", now=1000 + rounds.CLAIM_TTL_SECONDS))


class RegistryTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.registry = self.root / "packs.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_same_folder_registers_once_and_namesakes_get_suffix(self):
        first, twin = self.root / "a" / "pr1", self.root / "b" / "pr1"

        names = [serve.register(self.registry, first), serve.register(self.registry, first), serve.register(self.registry, twin)]

        self.assertEqual(names, ["pr1", "pr1", "pr1-2"])

    def test_forget_removes_only_that_folder(self):
        serve.register(self.registry, self.root / "pr1")
        serve.register(self.registry, self.root / "pr2")

        self.assertEqual(serve.forget(self.registry, self.root / "pr1"), "pr1")
        self.assertEqual(list(serve.load_registry(self.registry)), ["pr2"])

    def test_registering_live_port_preserves_pack_name_and_updates_old_registry(self):
        path = self.root / "pr1"
        serve.register(self.registry, path)
        self.assertEqual(serve.register(self.registry, path, 8123), "pr1")
        serve.register(self.registry, path)
        self.assertEqual(serve.load_registry(self.registry)["pr1"]["port"], 8123)

    def test_summary_counts_answers_waiting_for_owner_and_unsent_remarks(self):
        inputs = self.root / "pr1"
        rounds.write_json(inputs / "pack.json", {"title": "Разбор", "total": 5, "branch": "feature/TASK-1"})
        rounds.create_round(inputs, [{"id": "c1"}, {"id": "c2"}], "abc")
        rounds.write_json(inputs / "rounds" / "1-response.json", {"round": 1, "items": [
            {"id": "c1", "status": "answered", "text": "да"}, {"id": "c2", "status": "answered", "text": "нет"}]})
        rounds.write_json(inputs / "verdicts.json", {
            "c1": {"v": "bad", "sent": 1, "reply": {"round": 1, "v": "accept"}},
            "c2": {"v": "ask", "sent": 1},
            "c3": {"v": "bad"},
            "c4": {"v": "ok"}})

        summary = serve.pack_summary("pr1", inputs)

        self.assertEqual((summary["answers"], summary["draft"], summary["done"], summary["total"], summary["round"]), (1, 1, 4, 5, None))

    def test_summary_drops_an_answered_question_once_the_owner_chose_after_it(self):
        inputs = self.root / "pr1"
        rounds.create_round(inputs, [{"id": "c1", "verdict": "ask"}], "abc", kind="question")
        rounds.write_json(inputs / "rounds" / "1-response.json", {"round": 1, "items": [{"id": "c1", "status": "answered", "text": "потому что"}]})
        rounds.write_json(inputs / "verdicts.json", {"c1": {"v": "ok", "choice": "ok", "history": [{"round": 1, "v": "ask", "note": "почему?", "sent": 1}]}})

        summary = serve.pack_summary("pr1", inputs)

        self.assertEqual((summary["answers"], summary["draft"]), (0, 0))

    def test_summary_keeps_an_answer_on_a_draft_scenario_open_despite_an_old_accept_until_the_owner_rates_it_again(self):
        inputs = self.root / "pr1"
        rounds.write_json(inputs / "pack.json", {"title": "Черновик", "draft": True})
        rounds.write_json(inputs / "claims.json", {"head": "abc", "items": [{"id": "S-1", "claim": "ответ 200"}, {"id": "S-2", "claim": "ответ 404"}]})
        rounds.create_round(inputs, [{"id": "S-1", "verdict": "bad"}, {"id": "S-2", "verdict": "bad"}], "abc")
        rounds.write_json(inputs / "rounds" / "1-response.json", {"round": 1, "items": [
            {"id": "S-1", "status": "fixed", "text": "поправил"}, {"id": "S-2", "status": "fixed", "text": "поправил"}]})
        rounds.write_json(inputs / "verdicts.json", {
            "S-1": {"v": "bad", "sent": 1, "reply": {"round": 1, "v": "accept"}},
            "S-2": {"v": "bad", "choice": "bad", "note": "всё ещё не так", "history": [{"round": 1, "v": "bad", "sent": 1}]}})

        summary = serve.pack_summary("pr1", inputs)

        self.assertEqual((summary["answers"], summary["draft"]), (1, 1))


class ServeTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.inputs = Path(self.tmp.name) / "pr1"
        self.inputs.mkdir()
        (self.inputs / "page.html").write_text("<p>page</p>")
        self.registry = Path(self.tmp.name) / "packs.json"
        serve.register(self.registry, self.inputs)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), None)
        self.port = self.server.server_address[1]
        self.server.RequestHandlerClass = serve.make_handler(self.registry, self.port)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def call(self, method, path, body=None, headers=None):
        connection = HTTPConnection("127.0.0.1", self.port)
        sent = {"X-Review-Pack": "1", "Content-Type": "application/json", **(headers or {})}
        connection.request(method, path, body=None if body is None else json.dumps(body), headers=sent)
        response = connection.getresponse()
        status, data, location = response.status, response.read(), response.getheader("Location")
        connection.close()
        return status, data, location

    def test_api_requires_marker_header_and_own_host(self):
        self.assertEqual(self.call("GET", "/p/pr1/api/state", headers={"X-Review-Pack": ""})[0], 403)
        self.assertEqual(self.call("GET", "/api/packs", headers={"Host": "evil.test"})[0], 403)

    def test_allowed_extra_host_is_accepted(self):
        phone = {"Host": "172.20.10.3:8765"}
        self.assertEqual(self.call("GET", "/api/packs", headers=phone)[0], 403)
        self.server.RequestHandlerClass = serve.make_handler(self.registry, self.port, serve.extra_hosts("127.0.0.1", ["172.20.10.3"], 8765))
        self.assertEqual(self.call("GET", "/api/packs", headers=phone)[0], 200)

    def test_serves_pack_page_and_saves_verdicts(self):
        self.assertEqual(self.call("GET", "/p/pr1")[::2], (302, "/p/pr1/"))
        self.assertEqual(self.call("GET", "/p/pr1/")[:2], (200, b"<p>page</p>"))
        self.assertEqual(self.call("PUT", "/p/pr1/api/verdicts", {"c1": {"v": "bad"}})[0], 200)

        status, data, _ = self.call("GET", "/p/pr1/api/state")

        self.assertEqual(status, 200)
        self.assertEqual((json.loads(data)["pack"], json.loads(data)["verdicts"]["c1"]["v"]), ("pr1", "bad"))
        self.assertIn("at", json.loads(data)["verdicts"]["c1"])

    def test_two_pages_keep_independent_changes_and_report_conflicting_edits(self):
        url = "/p/pr1/api/verdicts"
        def edit(key, before, after):
            status, body, _ = self.call("PATCH", url, {key: {"before": before, "after": after}})
            return status, json.loads(body)
        _, first = edit("one", None, {"v": "ok"})
        _, second = edit("two", None, {"v": "ask"})
        self.assertEqual(edit("one", None, {"v": "bad"})[0], 409)
        saved = json.loads(self.call("GET", "/p/pr1/api/state")[1])["verdicts"]
        self.assertEqual(saved, {**first["saved"], **second["saved"]})
        self.assertEqual(edit("one", first["saved"]["one"], None)[0], 200)
        self.assertEqual(json.loads(self.call("GET", "/p/pr1/api/state")[1])["verdicts"], second["saved"])

    def test_broken_saved_ratings_are_reported_and_preserved(self):
        path = self.inputs / "verdicts.json"
        path.write_text("{broken")
        self.assertEqual(self.call("GET", "/p/pr1/api/state")[0], 500)
        status, _, _ = self.call("PATCH", "/p/pr1/api/verdicts", {"one": {"before": None, "after": {"v": "ok"}}})
        self.assertEqual((status, path.read_text()), (500, "{broken"))

    def test_retry_after_failed_rating_write_keeps_one_question(self):
        from unittest.mock import patch
        write = rounds.write_json
        def fail_ratings(path, value):
            if path.name == "verdicts.json":
                raise OSError("disk full")
            write(path, value)
        rounds.write_json(self.inputs / "scope.json", {"head": "abc", "amendments": [], "non_goals": [{"index": 4, "text": "Письма", "amendment": None}]})
        change = {"task:1": {"before": None, "after": {"v": "ask", "note": "почему?", "ask_now": True}, "submission": "retry-1"},
                  "scope:4": {"before": None, "after": {"what": "Шлём письмо", "index": 4, "ask_now": True}, "submission": "retry-2"}}
        url = "/p/pr1/api/verdicts"
        with patch.object(rounds, "write_json", side_effect=fail_ratings):
            self.assertEqual(self.call("PATCH", url, change)[0], 500)
        change["other"] = {"before": None, "after": {"v": "ok"}}
        status, body, _ = self.call("PATCH", url, change)
        self.assertEqual((status, json.loads(body)["questions"]), (200, {"task:1": 1, "scope:4": 2}))
        self.assertEqual(json.loads(body)["saved"]["scope:4"]["sent"], 2)
        self.assertEqual(len(rounds.load_rounds(self.inputs)), 2)

    def test_state_carries_draft_check_of_the_pack(self):
        (self.inputs / "pack.yaml").write_text("{}\n")
        error = {"where": "scenarios.yaml:S-1-2", "message": "retired.moved_to: 'S-1-1', ожидается список сценариев"}
        rounds.write_json(self.inputs / "draft-check.json", {"head": "abc", "errors": [error], "warnings": 0, "at": "2026-11-10T10:00:00"})

        build = json.loads(self.call("GET", "/p/pr1/api/state")[1])["build"]

        self.assertEqual(build["draft"], {"errors": [error], "total": 1, "warnings": 0})

    def test_saved_verdict_is_stamped_with_item_hash_and_pack_head_only_when_choice_changes(self):
        rounds.write_json(self.inputs / "decisions.json", {"head": "abc", "items": [{"id": "D-1", "hash": "111111111111"}]})
        (self.inputs / "pack.json").write_text(json.dumps({"head": "abc"}))
        self.call("PUT", "/p/pr1/api/verdicts", {"D-1": {"v": "ok", "choice": "opt0"}})
        first_at = json.loads((self.inputs / "verdicts.json").read_text())["D-1"]["at"]
        rounds.write_json(self.inputs / "decisions.json", {"head": "def", "items": [{"id": "D-1", "hash": "222222222222"}]})

        self.call("PUT", "/p/pr1/api/verdicts", {"D-1": {"v": "ok", "choice": "opt0", "sent": 1, "reply": {"round": 1, "v": "accept"}}})
        accepted = json.loads((self.inputs / "verdicts.json").read_text())["D-1"]
        self.call("PUT", "/p/pr1/api/verdicts", {"D-1": {"v": "bad", "choice": "opt1"}})
        rechosen = json.loads((self.inputs / "verdicts.json").read_text())["D-1"]

        self.assertEqual((accepted["hash"], accepted["head"], accepted["reply"]["v"]), ("111111111111", "abc", "accept"))
        self.assertEqual(accepted["at"], first_at)
        self.assertEqual(rechosen["hash"], "222222222222")

    def test_question_is_sent_at_once_as_its_own_round_and_other_verdicts_wait_for_the_batch(self):
        rounds.write_json(self.inputs / "claims.json", {"head": "abc", "items": [{"id": "c1", "title": "Возврат", "claim": "ответ 200", "code": ["a.scala:1"]}]})

        status, data, _ = self.call("PUT", "/p/pr1/api/verdicts", {"c1": {"v": "ask", "choice": "ask", "note": "почему 200?", "ask_now": True},
                                                                   "c2": {"v": "bad", "choice": "bad", "note": "не так"},
                                                                   "c3": {"v": "ask", "choice": "ask", "note": " ", "ask_now": True}})
        self.call("PUT", "/p/pr1/api/verdicts", {**json.loads((self.inputs / "verdicts.json").read_text()),
                                                 "c4": {"v": "ask", "choice": "ask", "note": "а это?", "ask_now": True}})
        batch = self.call("POST", "/p/pr1/api/rounds", {"head": "abc", "items": [{"id": "c2", "verdict": "bad", "note": "не так"}]})

        saved = json.loads((self.inputs / "verdicts.json").read_text())
        first = json.loads((self.inputs / "rounds" / "1-request.json").read_text())
        self.assertEqual((status, json.loads(data)["questions"]), (200, {"c1": 1}))
        self.assertEqual((first["kind"], [item["id"] for item in first["items"]], first["items"][0]["text"], first["items"][0]["note"]),
                         ("question", ["c1"], "ответ 200", "почему 200?"))
        self.assertEqual((saved["c1"]["sent"], saved["c4"]["sent"], "ask_now" in saved["c1"]), (1, 2, False))
        self.assertNotIn("sent", saved["c2"])
        self.assertNotIn("sent", saved["c3"])
        self.assertEqual((batch[0], json.loads(batch[1])["round"]), (200, 3))

    def test_question_after_an_answer_follows_up_the_answer_round(self):
        rounds.write_json(self.inputs / "claims.json", {"head": "abc", "items": [{"id": "c1", "claim": "ответ 200"}]})

        self.call("PUT", "/p/pr1/api/verdicts", {"c1": {"v": "ask", "choice": "ask", "note": "а при 404?", "ask_now": True,
                                                        "history": [{"round": 3, "v": "bad", "note": "не так", "sent": 3}]}})

        asked = json.loads((self.inputs / "rounds" / "1-request.json").read_text())["items"][0]
        self.assertEqual((asked["verdict"], asked["followup_of"]), ("ask", 3))

    def test_task_question_goes_out_as_its_own_round_with_pack_title_and_follow_up_link(self):
        (self.inputs / "pack.json").write_text(json.dumps({"title": "KO-1 · Возврат", "head": "abc"}))

        self.call("PUT", "/p/pr1/api/verdicts", {"task:1": {"v": "ask", "choice": "ask", "note": "Почему одна точка?", "ask_now": True}})
        saved = json.loads((self.inputs / "verdicts.json").read_text())
        self.call("PUT", "/p/pr1/api/verdicts", {**saved, "task:2": {"v": "ask", "choice": "ask", "note": "А для партнёров?", "ask_now": True,
                                                                      "followup_of": 1, "parent": "task:1"}})

        first = json.loads((self.inputs / "rounds" / "1-request.json").read_text())
        second = json.loads((self.inputs / "rounds" / "2-request.json").read_text())
        self.assertEqual((first["kind"], first["items"]), ("question", [{"id": "task:1", "kind": "task", "title": "KO-1 · Возврат", "text": "", "code": [],
                                                                         "verdict": "ask", "choice": "ask", "note": "Почему одна точка?"}]))
        self.assertEqual((second["items"][0]["id"], second["items"][0]["followup_of"]), ("task:2", 1))
        response = {"round": 1, "items": [{"id": "task:1", "status": "answered", "text": "Так решили в D-1."}]}
        self.assertEqual(rounds.check_response(first, response), [])

    def test_task_question_continuing_a_discussion_carries_its_thread_and_earlier_rounds(self):
        (self.inputs / "pack.json").write_text(json.dumps({"title": "KO-1 · Возврат", "head": "abc"}))
        ask = lambda note, **extra: {"v": "ask", "choice": "ask", "note": note, "ask_now": True, **extra}

        self.call("PUT", "/p/pr1/api/verdicts", {"task:1": ask("Почему одна точка?"), "task:4": ask("Что с письмами?")})
        saved = json.loads((self.inputs / "verdicts.json").read_text())
        self.call("PUT", "/p/pr1/api/verdicts", {**saved, "task:5": ask("А для партнёров?", followup_of=1, parent="task:1")})
        saved = json.loads((self.inputs / "verdicts.json").read_text())
        self.call("PUT", "/p/pr1/api/verdicts", {**saved, "task:6": ask("А для кассы?", followup_of=3, parent="task:5")})

        asked = json.loads((self.inputs / "rounds" / "4-request.json").read_text())["items"][0]
        self.assertEqual((asked["id"], asked["thread"], asked["thread_rounds"]), ("task:6", ["task:1", "task:5", "task:6"], [1, 3]))

    def test_product_question_note_goes_out_as_a_question_round_each_time_it_is_sent(self):
        rounds.write_json(self.inputs / "product.json", {"head": "abc", "items": [{"id": "D-1", "title": "Письмо", "question": "нужно ли?"}]})

        status, data, _ = self.call("PUT", "/p/pr1/api/verdicts", {"product:D-1": {"status": "closed", "resolution": "confirmed", "note": "Проверь, кто шлёт письмо", "ask_now": True}})
        saved = json.loads((self.inputs / "verdicts.json").read_text())
        self.call("PUT", "/p/pr1/api/verdicts", {"product:D-1": {**saved["product:D-1"], "note": "И для партнёров", "ask_now": True},
                                                 "product:D-2": {"status": "open", "note": " ", "ask_now": True}})

        first = json.loads((self.inputs / "rounds" / "1-request.json").read_text())
        second = json.loads((self.inputs / "rounds" / "2-request.json").read_text())
        final = json.loads((self.inputs / "verdicts.json").read_text())
        self.assertEqual(json.loads(data)["questions"], {"product:D-1": 1})
        self.assertEqual((first["kind"], first["items"]), ("question", [{"id": "product:D-1", "kind": "product", "title": "Письмо", "text": "нужно ли?",
                                                                         "code": [], "verdict": "ask", "choice": "ask", "note": "Проверь, кто шлёт письмо"}]))
        self.assertEqual((second["items"][0]["note"], final["product:D-1"]["sent"], final["product:D-1"]["note"]), ("И для партнёров", 2, "И для партнёров"))
        self.assertFalse((self.inputs / "rounds" / "3-request.json").exists())
        response = {"round": 1, "items": [{"id": "product:D-1", "status": "answered", "text": "Шлёт Kinoplan."}]}
        self.assertEqual(rounds.check_response(first, response), [])

    def test_scope_decision_goes_out_as_amendment_round_once_until_answered(self):
        rounds.write_json(self.inputs / "scope.json", {"head": "abc", "amendments": [], "non_goals": [{"index": 4, "text": "Письма", "amendment": None}]})
        rounds.create_round(self.inputs, [{"id": "c1"}], "abc")
        decision = {"what": "Шлём письмо", "index": 4, "ask_now": True}

        status, data, _ = self.call("PUT", "/p/pr1/api/verdicts", {"scope:4": decision})
        again = json.loads(self.call("PUT", "/p/pr1/api/verdicts", {"scope:4": decision})[1])

        request = json.loads((self.inputs / "rounds" / "2-request.json").read_text())
        self.assertEqual((status, json.loads(data)["questions"], again["questions"]), (200, {"scope:4": 2}, {}))
        self.assertEqual((request["kind"], request["items"]), ("amendment", [{"id": "scope:4", "kind": "amendment", "non_goal": "Письма", "index": 4,
                                                                              "what": "Шлём письмо"}]))
        self.assertFalse((self.inputs / "rounds" / "3-request.json").exists())

    def test_pending_hands_out_open_rounds_one_by_one(self):
        rounds.create_round(self.inputs, [{"id": "c1"}], "abc", kind="question")
        rounds.create_round(self.inputs, [{"id": "c2"}], "abc", kind="question")

        taken = []
        for by in ("a", "b", "c"):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                code = rounds.main(["pending", "--inputs", str(self.inputs), "--by", by])
            taken.append((code, out.getvalue().splitlines()[0] if code == 0 else None))

        self.assertEqual(taken, [(0, f"Раунд 1 · вопрос с карточки: {self.inputs / 'rounds' / '1-request.json'}"),
                                 (0, f"Раунд 2 · вопрос с карточки: {self.inputs / 'rounds' / '2-request.json'}"), (1, None)])

    def test_page_data_is_served_with_etag_and_unchanged_data_is_not_sent_again(self):
        self.assertEqual(self.call("GET", "/p/pr1/data.json")[0], 404)
        (self.inputs / "data.json").write_text('{"items": []}')
        connection = HTTPConnection("127.0.0.1", self.port)
        connection.request("GET", "/p/pr1/data.json")
        response = connection.getresponse()
        tag, body, cache = response.getheader("ETag"), response.read(), response.getheader("Cache-Control")
        connection.close()

        self.assertEqual((response.status, body, cache), (200, b'{"items": []}', "no-cache"))
        self.assertEqual(self.call("GET", "/p/pr1/data.json", headers={"If-None-Match": tag})[:2], (304, b""))
        self.assertEqual(self.call("GET", "/p/pr1/data.json", headers={"Host": "evil.test"})[0], 403)

    def test_unknown_pack_is_not_found(self):
        self.assertEqual(self.call("GET", "/p/nope/")[0], 404)

    def test_lists_packs_and_serves_overview(self):
        status, data, _ = self.call("GET", "/api/packs")

        self.assertEqual((status, [pack["name"] for pack in json.loads(data)]), (200, ["pr1"]))
        self.assertIn("Проверки", self.call("GET", "/")[1].decode())

    def test_batch_of_plain_confirmations_is_closed_at_once_and_a_noted_or_other_choice_waits_for_the_agent(self):
        rounds.write_json(self.inputs / "decisions.json", {"head": "abc", "items": [
            {"id": "D-1", "options": [{"id": "a"}, {"id": "b"}], "recommendation": "a"}]})
        rounds.write_json(self.inputs / "verdicts.json", {"c1": {"v": "ok", "choice": "ok"}, "c2": {"v": "ok", "choice": "ok", "note": "но проверь логи"},
                                                          "D-1": {"v": "ok", "choice": "opt0"}})
        plain = [{"id": "c1", "choice": "ok"}, {"id": "D-1", "choice": "opt0"}]

        first = self.call("POST", "/p/pr1/api/rounds", {"head": "abc", "items": [], "confirmed": plain})
        noted = self.call("POST", "/p/pr1/api/rounds", {"head": "abc", "items": [], "confirmed": [{"id": "c2", "choice": "ok"}]})
        with contextlib.redirect_stdout(io.StringIO()) as out:
            pending = rounds.main(["pending", "--inputs", str(self.inputs), "--by", "a"])

        response = json.loads((self.inputs / "rounds" / "1-response.json").read_text())
        self.assertEqual((json.loads(first[1]), response["status"], response["note"]), ({"round": 1}, "fixed", "только подтверждения"))
        self.assertTrue((self.inputs / "rounds" / "1-request.json").exists())
        self.assertEqual((json.loads(noted[1]), pending, out.getvalue().splitlines()[0].split(": ")[0]), ({"round": 2}, 0, "Раунд 2 · пачка замечаний"))
        self.assertFalse((self.inputs / "rounds" / "2-response.json").exists())
        self.assertFalse(serve.only_confirmations(self.inputs, {"items": [], "confirmed": [{"id": "D-1", "choice": "opt1"}]}))
        self.assertFalse(serve.only_confirmations(self.inputs, {"items": [], "confirmed": [{"id": "D-1", "choice": "opt0", "rewrites": ["c1"]}]}))

    def test_accepted_risk_with_its_reason_is_a_plain_confirmation(self):
        rounds.write_json(self.inputs / "verdicts.json", {"A-1": {"v": "ok", "choice": "risk", "note": "стенда нет"}})

        self.assertTrue(serve.only_confirmations(self.inputs, {"items": [], "confirmed": [{"id": "A-1", "choice": "risk"}]}))

    def test_requested_external_check_cannot_be_dispatched_as_a_confirmation(self):
        for key in ("items", "confirmed"):
            for stored, sent in (("verify", "ok"), ("ok", "verify")):
                with self.subTest(key=key, stored=stored, sent=sent):
                    rounds.write_json(self.inputs / "verdicts.json", {"A-1": {"v": "ok", "choice": stored}})
                    status, data, _ = self.call("POST", "/p/pr1/api/rounds", {key: [{"id": "A-1", "choice": sent}]})
                    self.assertEqual(status, 409)
                    self.assertIn("запрос проверки", json.loads(data)["error"])
                    self.assertEqual(rounds.load_rounds(self.inputs), [])

    def test_malformed_round_payload_returns_a_client_error_without_creating_a_round(self):
        for body in (["not an object"], {"items": {"id": "A-1"}}, {"confirmed": [None]}, {"items": [{"id": []}]}):
            with self.subTest(body=body):
                status, data, _ = self.call("POST", "/p/pr1/api/rounds", body)
                self.assertTrue(400 <= status < 500)
                self.assertTrue(json.loads(data)["error"])
                self.assertEqual(rounds.load_rounds(self.inputs), [])

    def test_fork_choice_in_a_batch_carries_scenarios_it_rewrites(self):
        rounds.write_json(self.inputs / "decisions.json", {"head": "abc", "items": [
            {"id": "D-1", "claims": ["S-10", "S-13", "S-14"], "options": [{"id": "a", "mark": "реализовано"}, {"id": "b", "rewrites": ["S-10", "S-13"]}, {"id": "c"}]}]})
        batch = {"head": "abc", "items": [{"id": "D-1", "verdict": "bad", "choice": "opt2"}],
                 "confirmed": [{"id": "D-1", "choice": "opt1"}, {"id": "S-10", "choice": "ok"}]}

        self.call("POST", "/p/pr1/api/rounds", batch)
        request = json.loads((self.inputs / "rounds" / "1-request.json").read_text())

        self.assertEqual(request["items"][0]["rewrites"], ["S-10", "S-13", "S-14"])
        self.assertEqual([item.get("rewrites") for item in request["confirmed"]], [["S-10", "S-13"], None])
        self.assertEqual(approvals.choice_rewrites({"claims": ["S-10"], "options": [{"id": "a", "mark": "реализовано"}]}, "opt0"), [])

    def test_implement_round_starts_only_in_task_pack_and_not_over_open_round(self):
        start = {"kind": "implement", "head": "abc", "note": " без миграций "}
        refused = self.call("POST", "/p/pr1/api/rounds", start)
        (self.inputs / "task.json").write_text("{}")
        rounds.create_round(self.inputs, [{"id": "task:1"}], "abc", kind="question")
        busy = self.call("POST", "/p/pr1/api/rounds", start)
        rounds.write_json(rounds.rounds_dir(self.inputs) / "1-response.json", {"round": 1, "items": [{"id": "task:1", "status": "answered", "text": "да"}]})

        with contextlib.redirect_stdout(io.StringIO()):
            status, data, _ = self.call("POST", "/p/pr1/api/rounds", start)

        request = json.loads((self.inputs / "rounds" / "2-request.json").read_text())
        self.assertEqual((refused[0], json.loads(refused[1])["error"]), (400, "запуск работы — только для пакета задачи"))
        self.assertEqual((busy[0], json.loads(busy[1])["error"]), (409, "идёт раунд 1"))
        self.assertEqual((status, json.loads(data)), (200, {"round": 2}))
        self.assertEqual((request["kind"], request["items"], request["note"]), ("implement", [], "без миграций"))

    def test_batch_of_confirmations_with_then_implement_starts_work_at_once(self):
        (self.inputs / "task.json").write_text("{}")
        rounds.write_json(self.inputs / "pack.json", {"head": "abc"})
        rounds.write_json(self.inputs / "verdicts.json", {"c1": {"v": "ok", "choice": "ok"}})
        batch = {"head": "abc", "items": [], "confirmed": [{"id": "c1", "choice": "ok"}], "then_implement": True, "note": " без миграций "}

        with contextlib.redirect_stdout(io.StringIO()) as out:
            status, data, _ = self.call("POST", "/p/pr1/api/rounds", batch)

        sent, work = (json.loads((self.inputs / "rounds" / f"{n}-request.json").read_text()) for n in (1, 2))
        self.assertEqual((status, json.loads(data)), (200, {"round": 1, "implement": 2}))
        self.assertEqual(sent["then_implement"], {"note": "без миграций"})
        self.assertEqual((work["kind"], work["after"], work["note"], work["head"]), ("implement", 1, "без миграций", "abc"))
        self.assertIn("pr1: раунд 2, работа по подписанному после раунда 1", out.getvalue())

    def test_batch_with_remarks_and_then_implement_starts_work_only_after_the_answer(self):
        (self.inputs / "task.json").write_text("{}")
        batch = {"head": "abc", "items": [{"id": "c1", "verdict": "bad"}], "then_implement": True}
        with contextlib.redirect_stdout(io.StringIO()):
            status, data, _ = self.call("POST", "/p/pr1/api/rounds", batch)
            serve.watch_step(self.registry, {}, rebuilds=False)
            waiting = len(rounds.load_rounds(self.inputs))
            rounds.write_json(rounds.rounds_dir(self.inputs) / "1-response.json", {"round": 1, "items": [{"id": "c1", "status": "fixed", "text": "сделал"}]})
            serve.watch_step(self.registry, {}, rebuilds=False)

        work = rounds.load_rounds(self.inputs)[1]["request"]
        self.assertEqual((status, json.loads(data), waiting), (200, {"round": 1}, 1))
        self.assertEqual((work["kind"], work["after"], work["note"]), ("implement", 1, ""))

    def test_then_implement_outside_task_pack_is_refused(self):
        batch = {"head": "abc", "items": [{"id": "c1", "verdict": "bad"}], "then_implement": True}

        status, data, _ = self.call("POST", "/p/pr1/api/rounds", batch)

        self.assertEqual((status, json.loads(data)["error"]), (400, "запуск работы — только для пакета задачи"))
        self.assertEqual(rounds.load_rounds(self.inputs), [])

    def test_retry_drops_responder_failure(self):
        rounds.write_json(self.inputs / "respond-failure.json", {"round": 3, "error": "таймаут"})

        with contextlib.redirect_stdout(io.StringIO()):
            first = self.call("POST", "/p/pr1/api/respond/retry")
            again = self.call("POST", "/p/pr1/api/respond/retry")

        self.assertEqual([(status, json.loads(data)) for status, data, _ in (first, again)], [(200, {"ok": True})] * 2)
        self.assertFalse((self.inputs / "respond-failure.json").exists())

    def test_creates_round_and_refuses_second_until_answered(self):
        status, data, _ = self.call("POST", "/p/pr1/api/rounds", {"head": "abc", "items": [{"id": "c1"}]})

        self.assertEqual((status, json.loads(data)), (200, {"round": 1}))
        self.assertTrue((self.inputs / "rounds" / "1-request.json").exists())
        self.assertEqual(self.call("POST", "/p/pr1/api/rounds", {"head": "abc", "items": [{"id": "c2"}]})[0], 409)


class WatchTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.repo, self.spec, self.inputs = root / "repo", root / "spec", root / "pack"
        for folder in (self.repo, self.spec, self.inputs):
            folder.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "base"], cwd=self.repo, check=True)
        (self.spec / "scenarios.yaml").write_text("[]\n")
        (root / "journal.yaml").write_text("[]\n")
        (self.inputs / "pack.yaml").write_text(yaml.safe_dump({"spec": str(self.spec), "journal": str(root / "journal.yaml"), "repo": str(self.repo), "mutations": ""}))
        self.registry = root / "packs.json"
        serve.register(self.registry, self.inputs)
        self.calls = []

    def tearDown(self):
        self.tmp.cleanup()

    def run_rebuild(self, args, **kwargs):
        self.calls.append(args[-2:])
        return subprocess.CompletedProcess(args, 0, "", "")

    def test_pack_is_rebuilt_once_when_spec_or_head_changes_and_not_on_first_look(self):
        seen = {}
        with contextlib.redirect_stdout(io.StringIO()) as out:
            serve.watch_once(self.registry, seen, self.run_rebuild)
            serve.watch_once(self.registry, seen, self.run_rebuild)
            path = self.spec / "scenarios.yaml"
            os.utime(path, (path.stat().st_atime, path.stat().st_mtime + 10))
            serve.watch_once(self.registry, seen, self.run_rebuild)
            serve.watch_once(self.registry, seen, self.run_rebuild)
            subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "next"], cwd=self.repo, check=True)
            serve.watch_once(self.registry, seen, self.run_rebuild)

        self.assertEqual(self.calls, [["rebuild", str(self.inputs.resolve())]] * 2)
        self.assertEqual(out.getvalue().count("pack: пересборка готова"), 2)

    def test_pack_is_rebuilt_when_its_weakening_file_changes(self):
        weakening = Path(self.tmp.name) / "weakening.json"
        weakening.write_text('{"items": []}')
        saved = yaml.safe_load((self.inputs / "pack.yaml").read_text())
        (self.inputs / "pack.yaml").write_text(yaml.safe_dump({**saved, "weakening": str(weakening)}))
        seen = {}
        with contextlib.redirect_stdout(io.StringIO()):
            serve.watch_once(self.registry, seen, self.run_rebuild)
            os.utime(weakening, (weakening.stat().st_atime, weakening.stat().st_mtime + 10))
            serve.watch_once(self.registry, seen, self.run_rebuild)

        self.assertEqual(len(self.calls), 1)

    def test_pack_is_rebuilt_when_its_judge_file_changes(self):
        judge = Path(self.tmp.name) / "judge.yaml"
        judge.write_text("[]\n")
        saved = yaml.safe_load((self.inputs / "pack.yaml").read_text())
        (self.inputs / "pack.yaml").write_text(yaml.safe_dump({**saved, "judge": str(judge)}))
        seen = {}
        with contextlib.redirect_stdout(io.StringIO()):
            serve.watch_once(self.registry, seen, self.run_rebuild)
            os.utime(judge, (judge.stat().st_atime, judge.stat().st_mtime + 10))
            serve.watch_once(self.registry, seen, self.run_rebuild)

        self.assertEqual(len(self.calls), 1)

    def test_failed_rebuild_is_remembered_for_the_page_until_next_success(self):
        failing = lambda args, **kwargs: subprocess.CompletedProcess(args, 1, "", "Страница не собрана: исправь пакет\n")
        base = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=self.repo, capture_output=True, text=True, check=True).stdout.strip()
        (self.inputs / "pack.json").write_text(json.dumps({"head": base}))
        seen = {}
        with contextlib.redirect_stdout(io.StringIO()):
            serve.watch_once(self.registry, seen, failing)
            subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "next"], cwd=self.repo, check=True)
            serve.watch_once(self.registry, seen, failing)
            failed = serve.build_status(self.inputs)
            path = self.spec / "scenarios.yaml"
            os.utime(path, (path.stat().st_atime, path.stat().st_mtime + 10))
            serve.watch_once(self.registry, seen, self.run_rebuild)

        self.assertEqual((failed["behind"], failed["error"]), (True, "Страница не собрана: исправь пакет"))
        self.assertIsNone(serve.build_status(self.inputs)["error"])

    def test_pack_built_on_current_head_is_not_behind(self):
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.repo, capture_output=True, text=True, check=True).stdout.strip()
        (self.inputs / "pack.json").write_text(json.dumps({"head": head[:9]}))

        self.assertEqual(serve.build_status(self.inputs), {"built": head[:9], "head": head, "behind": False, "error": None, "errors": [],
                                                               "draft": None})

    def git_head(self):
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.repo, capture_output=True, text=True, check=True).stdout.strip()

    def commit(self):
        subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "next"], cwd=self.repo, check=True)

    def touch_spec(self):
        path = self.spec / "scenarios.yaml"
        os.utime(path, (path.stat().st_atime, path.stat().st_mtime + 10))

    def test_failed_rebuild_keeps_validator_errors_from_output(self):
        output = "Ошибки (2):\n  scenarios.yaml:S-1-1: нет then\n  claims.json:c1: нет кода\nПредупреждения (1):\n  мелочь\n"
        failing = lambda args, **kwargs: subprocess.CompletedProcess(args, 1, output + "Страница не собрана: исправь пакет\n", "")
        seen = {}
        with contextlib.redirect_stdout(io.StringIO()):
            serve.watch_once(self.registry, seen, failing)
            self.touch_spec()
            serve.watch_once(self.registry, seen, failing)

        failure = json.loads((self.inputs / "rebuild-failure.json").read_text())
        self.assertEqual((failure["error"], failure["errors"]),
                         ("Страница не собрана: исправь пакет", ["scenarios.yaml:S-1-1: нет then", "claims.json:c1: нет кода"]))

    def test_failure_is_hidden_once_pack_is_built_on_later_head_and_shown_on_current_one(self):
        failed_at = self.git_head()
        rounds.write_json(self.inputs / "rebuild-failure.json", {"head": failed_at, "error": "упала", "errors": ["S-1-1: нет then"]})
        (self.inputs / "pack.json").write_text(json.dumps({"head": failed_at[:9]}))
        current = serve.build_status(self.inputs)
        self.commit()
        (self.inputs / "pack.json").write_text(json.dumps({"head": self.git_head()[:9]}))

        stale = serve.build_status(self.inputs)

        self.assertEqual((current["error"], current["errors"]), ("упала", ["S-1-1: нет then"]))
        self.assertEqual((stale["error"], stale["errors"]), (None, []))

    def test_pack_is_not_rebuilt_while_its_round_is_claimed_and_is_rebuilt_after(self):
        rounds.create_round(self.inputs, [{"id": "c1"}], "abc")
        seen = {}
        with contextlib.redirect_stdout(io.StringIO()) as out:
            serve.watch_once(self.registry, seen, self.run_rebuild)
            rounds.claim_round(self.inputs, 1, "sayso respond")
            self.touch_spec()
            serve.watch_once(self.registry, seen, self.run_rebuild)
            self.commit()
            serve.watch_once(self.registry, seen, self.run_rebuild)
            during = list(self.calls)
            rounds.write_json(self.inputs / "rounds" / "1-response.json", {"round": 1, "items": []})
            serve.watch_once(self.registry, seen, self.run_rebuild)
            serve.watch_once(self.registry, seen, self.run_rebuild)

        self.assertEqual((during, len(self.calls)), ([], 1))
        self.assertEqual(out.getvalue().count("pack: пересборка отложена, ответчик разбирает раунд 1"), 1)

    def test_failure_lines_take_last_error_block_and_cut_it_to_eight(self):
        output = "\n".join(["Ошибки (1):", "  старая", "Ошибки (10):", *[f"  ошибка {n}" for n in range(10)], "Предупреждения (1):", "  мелочь",
                            "Страница не собрана"])

        self.assertEqual(serve.failure_lines(output), [*[f"ошибка {n}" for n in range(7)], "и ещё 3"])

    def test_failure_lines_without_error_block_give_last_three_lines(self):
        output = "Traceback (most recent call last):\n  File \"x.py\"\n\n    raise\nKeyError: 'spec'\n"

        self.assertEqual(serve.failure_lines(output), ['File "x.py"', "raise", "KeyError: 'spec'"])

    def test_build_status_gives_first_ten_draft_errors_with_total(self):
        errors = [{"where": f"scenarios.yaml:S-1-{n}", "message": "источник 'review'"} for n in range(12)]
        rounds.write_json(self.inputs / "draft-check.json", {"head": "abc", "errors": errors, "warnings": 3, "at": "2026-11-10T10:00:00"})

        draft = serve.build_status(self.inputs)["draft"]

        self.assertEqual((draft["errors"], draft["total"], draft["warnings"]), (errors, 12, 3))


class ValidateTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.git("init", "-q")
        self.write("app/A.kt", "\n".join(f"line {n}" for n in range(1, 11)))
        self.base = self.commit("base")
        self.write("app/A.kt", "\n".join(f"changed {n}" for n in range(1, 11)))
        self.write("app/B.kt", "object B")
        self.write("app/test/ASpec.kt", "class ASpec")
        self.head = self.commit("head")
        self.inputs = self.root / "pack"
        self.pack = {
            "tour.json": {"head": self.head, "flows": [{"id": "f1", "title": "Поток", "steps": [
                {"title": "Шаг", "files": [{"path": "app/A.kt", "lines": "1-5"}], "claims": ["c1"]}]}],
                "mechanical": [{"category": "DI", "files": ["app/B.kt"], "note": "только регистрация"}], "uncovered": []},
            "claims.json": {"head": self.head, "items": [{"id": "c1", "flow": "f1", "title": "Правило A", "claim": "A делает так",
                "code": ["app/A.kt:3"], "evidence": {"level": "unit-test", "refs": ["ASpec: делает так"]}, "risk": "high"}]},
            "assumptions.json": {"head": self.head, "items": [{"id": "a1", "title": "Касса отвечает так", "assumption": "касса отвечает так",
                "system": "касса", "status": "unverified", "severity": "high", "code": ["app/A.kt:4"]}]},
            "decisions.json": {"head": self.head, "items": [{"id": "d1", "title": "Выбран вариант", "decision": "выбран вариант",
                "source": "agent", "claims": ["c1"], "assumptions": ["a1"], "code": ["app/A.kt:5"]}]},
            "tests.json": {"head": self.head, "items": [{"file": "app/test/ASpec.kt", "spec": "ASpec", "tests": [{"group": "A", "name": "делает так", "line": 1}]}]},
        }
        self.save()

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args):
        return subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=self.root, capture_output=True, text=True, check=True).stdout

    def write(self, path, text):
        (self.root / path).parent.mkdir(parents=True, exist_ok=True)
        (self.root / path).write_text(text)

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD").strip()

    def save(self):
        for name, data in self.pack.items():
            rounds.write_json(self.inputs / name, data)

    def errors(self):
        self.save()
        return validate.validate(self.root, self.inputs, self.base, self.head).errors

    def test_consistent_pack_passes(self):
        self.assertEqual(self.errors(), [])

    def test_file_made_for_other_commit_or_without_commit_is_rejected(self):
        self.pack["claims.json"]["head"] = self.base
        del self.pack["tour.json"]["head"]

        errors = self.errors()

        self.assertIn(f"claims.json: сделан по {self.base[:9]}, а проверяется {self.head[:9]}", errors)
        self.assertIn("tour.json: нет поля head — непонятно, по какому коммиту сделан файл", errors)

    def test_changed_file_outside_flows_and_mechanics_is_reported(self):
        self.pack["tour.json"]["mechanical"] = []

        self.assertIn("tour.json: app/B.kt изменён, но не попал ни в поток, ни в механику", self.errors())

    def test_reference_past_end_of_file_is_reported(self):
        self.pack["claims.json"]["items"][0]["code"] = ["app/A.kt:42"]

        self.assertIn("claims.json:c1: app/A.kt:42: в файле всего 10 строк", self.errors())

    def test_claimed_test_missing_from_index_is_reported(self):
        self.pack["claims.json"]["items"][0]["evidence"]["refs"] = ["ASpec: проверяет другое"]

        self.assertIn("claims.json:c1: в ASpec нет теста «проверяет другое»", self.errors())

    def test_owner_decision_needs_source_and_links_must_exist(self):
        self.pack["decisions.json"]["items"][0].update({"source": "owner", "claims": ["c9"]})

        errors = self.errors()

        self.assertIn("decisions.json:d1: «решил владелец» без ссылки на его слова (source_ref)", errors)
        self.assertIn("decisions.json:d1: утверждения c9 нет в claims.json", errors)

    def test_flow_level_files_count_as_coverage(self):
        self.pack["tour.json"]["flows"] = [{"id": "f1", "title": "Поток", "files": ["app/A.kt:1-5"]}]

        self.assertEqual(self.errors(), [])

    def test_unopened_test_is_a_warning_and_unknown_assumption_link_an_error(self):
        claim = self.pack["claims.json"]["items"][0]
        claim["evidence"]["checked"] = False
        claim["assumptions"] = ["a9"]
        self.save()

        report = validate.validate(self.root, self.inputs, self.base, self.head)

        self.assertIn("claims.json:c1: допущения a9 нет в assumptions.json", report.errors)
        self.assertIn("claims.json:c1: тест подобран по названию, тело не открывали", report.warnings)

    def test_retired_moved_to_as_string_in_pack_is_a_warning_not_an_error(self):
        self.pack["claims.json"]["items"][0]["retired"] = {"by": "d1", "moved_to": "c9"}
        self.save()

        report = validate.validate(self.root, self.inputs, self.base, self.head)

        self.assertEqual(report.errors, [])
        self.assertIn("claims.json:c1: retired.moved_to: 'c9', ожидается список сценариев", report.warnings)

    def test_items_whose_code_changed_after_pack_are_stale(self):
        self.write("app/A.kt", "fixed")
        after = self.commit("fix")

        stale = validate.stale_items(self.root, self.inputs, self.head, after)

        self.assertEqual(sorted(item["id"] for item in stale), ["a1", "c1", "d1"])


if __name__ == "__main__":
    unittest.main()
