import contextlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import yaml

from sayso import approvals, draft_pack, gate, page, pin_pack, pins, questions, rebuild, rounds, status, task_pack, test_links, timing, validate
from test_pin import JOURNAL, SPEC_FILE, PinFixture

DECISIONS = [{"id": "D-1-1", "title": "Ответ при недоступном Redis", "question": "что отвечать",
              "options": [{"id": "a", "text": "409", "consequence": "как параллельный"}, {"id": "b", "text": "503", "consequence": "текст ошибки"}],
              "recommendation": "a", "raised": "implementation", "implemented": "a", "cause": "Refund.scala:1", "blocking": False, "scenarios": ["S-1-1"]},
             {"id": "D-1-2", "title": "Блокирующая развилка", "question": "что делать",
              "options": [{"id": "a", "text": "так", "consequence": "одно"}, {"id": "b", "text": "иначе", "consequence": "другое"}],
              "recommendation": "a", "raised": "implementation", "blocking": True, "scenarios": []}]

PART_TWO = {"scenario": "S-1-1", "tests": [{"module": "ok-admin", "suite": "controllers.RefundSpec", "name": "S-1-2 возврат без права отклонён"},
                                           JOURNAL[1]["tests"][0]],
            "red": {"how": "assert", "tail": "500"}, "green": True, "commits": ["abc1234", "def5678"],
            "mutation": {"file": "ok_admin/app/Other.scala", "old": "a", "new": "b", "module": "ok-admin", "tests": ["controllers.RefundSpec"]}}


class TaskFixture(PinFixture):

    def setUp(self):
        super().setUp()
        self.write("spec/changes/KO-1/decisions.yaml", yaml.safe_dump(DECISIONS, allow_unicode=True))
        self.write_journal([*JOURNAL, PART_TWO])

    def sign(self, entries):
        (self.spec / "approvals.yaml").write_text(yaml.safe_dump(entries, allow_unicode=True, sort_keys=False))

    def signature(self, item_id, **fields):
        kind, item = next((kind, item) for kind, items in approvals.load_draft(self.spec).items() if kind != "change"
                          for item in items if item.get("id") == item_id)
        return {"id": item_id, "hash": approvals.item_hash(kind, item), "by": "anna", "at": "2026-11-01T10:00", **fields}

    def closed_forks(self, chosen="a"):
        return [self.signature("D-1-1", chosen=chosen, chosen_via="manual"), self.signature("D-1-2", chosen="a", chosen_via="recommendation")]

    def task_meta(self):
        return json.loads((self.pack / "task.json").read_text())

    def build_task(self, *flags):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            task_pack.main(["--spec", str(self.spec), "--journal", str(self.journal), "--repo", str(self.root), "--out", str(self.pack),
                            "--head", self.head, "--title", "KO-1", *flags])
        self.output = out.getvalue()
        return {item["id"]: item for name in ("claims.json", "decisions.json", "assumptions.json")
                for item in json.loads((self.pack / name).read_text())["items"]}

    def approve_task(self, verdicts):
        rounds.write_json(self.pack / "verdicts.json", verdicts)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            approvals.main(["--pack", str(self.pack), "--draft", str(self.spec), "--by", "kirill"])
        return yaml.safe_load((self.spec / "approvals.yaml").read_text()), yaml.safe_load((self.spec / "pins.yaml").read_text()), out.getvalue()


class TaskPackTests(TaskFixture):

    def test_explicit_links_survive_a_clean_checkout_without_journal_or_new_signatures(self):
        (self.spec / "change.yaml").write_text((self.spec / "change.yaml").read_text() + f"base: {self.head}\n")
        self.sign([*self.closed_forks(), self.signature("S-1-1", verdict="approved")])
        scenarios = self.spec / "scenarios.yaml"
        scenarios.write_text(scenarios.read_text().replace("  source: jira\n", "  source: jira\n  tests:\n    - {name: прежняя запись} # оставить\n", 1))
        sign = (self.spec / "approvals.yaml").read_bytes()
        pinned = self.spec / "pins.yaml"
        pinned.write_text("[] # подписи владельца\n")
        self.build_task()
        command = ["--pack", str(self.pack), "--scenario", "S-1-1", "--test", JOURNAL[1]["tests"][0]["name"], "--json"]
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(test_links.main(command), 0)
        found = json.loads(out.getvalue())["add"]
        self.assertEqual([(row["scenario"], row["file"]) for row in found], [("S-1-1", SPEC_FILE)])
        self.assertNotIn(JOURNAL[1]["tests"][0]["name"], scenarios.read_text())

        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(test_links.main([*command, "--write"]), 0)
        self.assertEqual(json.loads(out.getvalue())["written"], ["S-1-1"])
        self.assertIn("    - {name: прежняя запись} # оставить\n", scenarios.read_text())
        self.assertEqual(((self.spec / "approvals.yaml").read_bytes(), pinned.read_text()), (sign, "[] # подписи владельца\n"))
        self.assertEqual(gate.assess(self.spec)["debt"]["unsigned"][0]["id"], "S-1-2")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(test_links.main([*command, "--write"]), 0)
        self.assertEqual(json.loads(out.getvalue())["written"], [])

        self.write(SPEC_FILE, (self.root / SPEC_FILE).read_text().replace("status mustBe 200", "status mustBe 202"))
        self.git("add", "spec", SPEC_FILE)
        self.git("commit", "-qm", "linked tests")
        cloned = self.root / "clone"
        self.git("clone", "-q", str(self.root), str(cloned))
        pack = cloned / "pack"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(task_pack.main(["--spec", str(cloned / "spec/changes/KO-1"), "--repo", str(cloned), "--out", str(pack),
                                             "--head", "HEAD", "--title", "KO-1"]), 0)
            self.assertEqual(rebuild.main([str(pack), "--keep-pins"]), 0)
        self.assertFalse((cloned / "local/journal.yaml").exists())
        report = json.loads((pack / "test-coverage.json").read_text())
        self.assertEqual(report["counts"], {"new": 0, "changed": 1, "linked": 1, "unlinked": 0})
        pin = next(item for item in json.loads((pack / "claims.json").read_text())["items"] if item["id"] == "pin:S-1-1")
        self.assertEqual([test["name"] for test in pin["pin"]["tests"]], [JOURNAL[1]["tests"][0]["name"]])
        self.assertEqual((pin["pin"]["reds"], pin["pin"]["commits"], pin["pin"]["mutations"]), ([], [], []))

    def test_task_pack_and_handoff_report_unlinked_tests_without_new_gate_debt(self):
        change = self.spec / "change.yaml"
        change.write_text(change.read_text() + f"base: {self.head}\n")
        self.write("sales/test/UnlinkedSpec.scala", 'class UnlinkedSpec {\n  "сумма операции" in { total mustBe 10 }\n}\n')
        expected = gate.assess(self.spec)["debt"]

        self.build_task()
        details = json.loads((self.pack / "test-coverage.json").read_text())
        facts = status.status(self.spec, self.pack, rebuild.load(self.pack))

        self.assertEqual(details["items"], [{"repo": "primary", "file": "sales/test/UnlinkedSpec.scala", "line": 2,
                                             "name": "сумма операции", "kind": "new"}])
        self.assertEqual(facts["pack"]["test_coverage"]["counts"]["unlinked"], 1)
        self.assertIn("без привязки к применимому сценарию 1", self.output)
        self.assertIn("без привязки к применимому сценарию 1", status.report(facts))
        self.assertEqual(facts["gate"]["debt"], expected)

    def test_status_reports_changed_test_report_instead_of_reusing_its_counts(self):
        self.build_task()
        report = self.pack / "test-coverage.json"
        report.write_text(report.read_text() + "\n")
        (self.pack / "claims.json").unlink()

        facts = status.status(self.spec, self.pack, rebuild.load(self.pack))

        self.assertEqual(facts["pack"]["changed_inputs"]["outputs"], ["claims.json", "test-coverage.json"])
        self.assertEqual(facts["pack"]["test_coverage"]["state"], "unavailable")

    def test_journal_records_of_one_scenario_merge_into_one_pin_item(self):
        pin = self.build_task()["pin:S-1-1"]["pin"]

        self.assertEqual([test["name"] for test in pin["tests"]], ["S-1-1 админ возвращает продажу", "S-1-2 возврат без права отклонён"])
        self.assertEqual(pin["commits"], ["abc1234", "def5678"])
        self.assertEqual([red["how"] for red in pin["reds"]], ["compile", "assert"])
        self.assertEqual([mutation["file"] for mutation in pin["mutations"]], ["ok_admin/app/Refund.scala", "ok_admin/app/Other.scala"])

    def test_scenario_as_spec_item_and_as_pin_test_have_different_keys_and_pass_validation(self):
        items = self.build_task()

        self.assertEqual((items["S-1-1"]["phase"], items["pin:S-1-1"]["phase"], items["pin:S-1-1"]["scenario"]), ("forks", "tests", "S-1-1"))
        self.assertEqual(validate.validate(self.root, self.pack, "HEAD", self.head).errors, [])

    def queue(self, items):
        return [item["id"] for item in sorted((item for item in items.values() if item["queue"]), key=lambda item: item["order"])]

    def test_queue_puts_blocking_decision_first_then_goes_by_flow_and_signed_stay_read_only(self):
        self.sign([self.signature("S-1-1", verdict="approved"), {**self.signature("S-1-2", verdict="approved"), "hash": "000000000000"}])

        items = self.build_task()

        self.assertEqual(self.queue(items), ["D-1-2", "D-1-1", "S-1-2"])
        self.assertEqual([items[item_id]["queue_flow"] for item_id in ("D-1-1", "S-1-2", "D-1-2")], ["f1", "f1", ""])
        self.assertEqual((items["S-1-1"]["readonly"], items["S-1-1"]["signed"]), (True, "верно, anna 2026-11-01T10:00"))
        self.assertIn("текст изменился после подписи", items["S-1-2"]["stale"])
        self.assertEqual((items["pin:S-1-2"]["section"], items["pin:S-1-2"]["queue"]), ("optional", False))
        self.assertEqual(json.loads((self.pack / "pack.json").read_text())["total"], 3)

    def test_unsigned_decision_locks_test_signing(self):
        self.sign(self.closed_forks()[1:])

        items = self.build_task()

        self.assertEqual(self.task_meta()["tests_locked"], True)
        self.assertEqual((self.task_meta()["open_forks"], self.task_meta()["open_reworks"]), (["D-1-1"], []))
        self.assertEqual((items["pin:S-1-1"]["queue"], items["pin:S-1-1"]["locked"]), (False, True))

    def test_choice_other_than_implemented_locks_tests_until_rework_is_accepted(self):
        self.sign(self.closed_forks(chosen="b"))

        self.build_task()

        self.assertEqual((self.task_meta()["tests_locked"], self.task_meta()["open_forks"], self.task_meta()["open_reworks"]), (True, [], ["D-1-1"]))

    def test_accepted_rework_and_closed_forks_open_high_tests_before_resigns(self):
        self.sign([*self.closed_forks(chosen="b"), {**self.signature("S-1-2", verdict="approved"), "hash": "000000000000"}])

        items = self.build_task("--rework-done", "D-1-1")

        self.assertEqual(self.task_meta()["tests_locked"], False)
        self.assertEqual(self.queue(items), ["S-1-1", "pin:S-1-1", "S-1-2"])
        self.assertNotIn("locked", items["pin:S-1-1"])

    def test_pinned_test_with_current_body_leaves_queue_and_changed_body_returns_as_stale(self):
        self.sign(self.closed_forks())
        tests = self.build_task()["pin:S-1-1"]["pin"]["tests"]
        pins = [{"scenario": "S-1-1", "test": pin_pack.test_key(test), "body_hash": test["body_hash"], "by": "anna", "at": "2026-11-01T10:00",
                 "verdict": "approved"} for test in tests]
        (self.spec / "pins.yaml").write_text(yaml.safe_dump(pins, allow_unicode=True))

        self.assertEqual(self.build_task()["pin:S-1-1"]["signed"], "тест про это, anna 2026-11-01T10:00")

        (self.spec / "pins.yaml").write_text(yaml.safe_dump([{**pins[0], "body_hash": "000000000000"}, pins[1]], allow_unicode=True))
        item = self.build_task()["pin:S-1-1"]

        self.assertEqual((item["queue"], item["stale"]), (True, "тесты изменились после подписи: было «тест про это», anna 2026-11-01T10:00"))

    def test_pin_and_resign_items_carry_why_they_are_queued(self):
        self.sign([*self.closed_forks(), self.signature("S-1-1", verdict="approved"), {**self.signature("S-1-2", verdict="approved"), "hash": "000000000000"}])
        items = self.build_task()
        first = items["pin:S-1-1"]
        tests = first["pin"]["tests"]
        (self.spec / "pins.yaml").write_text(yaml.safe_dump([{"scenario": "S-1-1", "test": pin_pack.test_key(tests[0]), "body_hash": "000000000000",
                                                              "by": "anna", "at": "2026-11-03T10:00", "verdict": "approved"}], allow_unicode=True))

        changed = self.build_task()

        self.assertEqual((first["pin_reason"], first["scenario_signed_at"]), ({"kind": "first"}, "2026-11-01T10:00"))
        self.assertEqual(changed["pin:S-1-1"]["pin_reason"], {"kind": "changed", "at": "2026-11-03T10:00"})
        self.assertEqual(changed["S-1-2"]["resign_at"], "2026-11-01T10:00")

    def test_rebuild_keeps_owner_verdicts(self):
        self.build_task()
        verdicts = {"D-1-1": {"v": "ok", "choice": "opt0"}, "pin:S-1-1": {"v": "ok", "choice": "ok"}}
        rounds.write_json(self.pack / "verdicts.json", verdicts)

        self.build_task()

        self.assertEqual(json.loads((self.pack / "verdicts.json").read_text()), verdicts)

    def test_rebuild_keeps_responder_session_and_switch(self):
        self.build_task()
        saved = yaml.safe_load((self.pack / "pack.yaml").read_text())
        (self.pack / "pack.yaml").write_text(yaml.safe_dump({**saved, "session": "abc", "respond": False}))

        self.build_task()

        saved = yaml.safe_load((self.pack / "pack.yaml").read_text())
        self.assertEqual((saved["session"], saved["respond"]), ("abc", False))

    def test_session_flag_sets_responder_session_of_new_pack(self):
        self.build_task("--session", "abc")

        self.assertEqual(yaml.safe_load((self.pack / "pack.yaml").read_text())["session"], "abc")

    def test_session_flag_does_not_replace_saved_responder_session(self):
        self.build_task("--session", "abc")

        self.build_task("--session", "other")

        self.assertEqual(yaml.safe_load((self.pack / "pack.yaml").read_text())["session"], "abc")

    def test_page_shows_task_items_with_test_bodies_for_pins(self):
        self.build_task()
        out = self.pack / "page.html"

        subprocess.run([sys.executable, "-m", "sayso.page", "--inputs", str(self.pack), "--head", self.head, "--title", "KO-1",
                        "--out", str(out)], cwd=self.root, capture_output=True, text=True, check=True)

        data = json.loads((out.parent / "data.json").read_text())
        items = {item["id"]: item for item in data["items"]}
        self.assertTrue(data["task"])
        self.assertEqual(items["pin:S-1-1"]["excerpts"][0]["focus"], [11, 11])
        self.assertEqual(items["S-1-1"]["excerpts"], [])
        page = out.read_text()
        self.assertIn('class="qv-code"', page)
        self.assertNotIn("qv-focus", page)
        self.assertNotIn("data-setmode", page)
        self.assertEqual(data["taskLock"], {"tests_locked": True, "open_forks": ["D-1-1", "D-1-2"], "open_reworks": []})
        self.assertFalse(any(item["claim"]["queue"] for item in data["items"] if item["id"].startswith("pin:")))
        self.assertEqual(json.loads((self.pack / "pack.json").read_text())["total"], 4)


    def write_non_goals(self):
        self.write("spec/changes/KO-1/change.yaml", "task: KO-1\ngoal: Админ возвращает продажу\nrepos: [online]\n"
                   "non_goals: [Партнёрский API, Письма о возврате]\n")

    def test_task_pack_writes_scope_with_non_goals_by_index(self):
        self.write_non_goals()

        self.build_task()

        scope = json.loads((self.pack / "scope.json").read_text())
        self.assertEqual(scope, {"head": self.head, "amendments": [],
                                 "non_goals": [{"index": 0, "text": "Партнёрский API", "amendment": None},
                                               {"index": 1, "text": "Письма о возврате", "amendment": None}]})

    def test_task_page_puts_scope_into_data(self):
        self.write_non_goals()
        self.build_task()
        out = self.pack / "page.html"

        subprocess.run([sys.executable, "-m", "sayso.page", "--inputs", str(self.pack), "--head", self.head, "--title", "KO-1",
                        "--out", str(out)], cwd=self.root, capture_output=True, text=True, check=True)

        data = json.loads((out.parent / "data.json").read_text())
        self.assertEqual([entry["text"] for entry in data["scope"]["non_goals"]], ["Партнёрский API", "Письма о возврате"])

class VerdictHashTests(TaskFixture):

    def test_same_choice_with_longer_history_is_stamped_again(self):
        old = {"D-1": {"v": "ok", "choice": "opt1", "hash": "aaaaaaaaaaaa", "head": "h1"}}
        new = {"D-1": {"v": "ok", "choice": "opt1", "history": [{"choice": "opt1", "stale": True}]}}

        self.assertEqual(approvals.stamp(old, new, {"D-1": {"hash": "bbbbbbbbbbbb"}}, "h2")["D-1"]["hash"], "bbbbbbbbbbbb")

    def test_same_verdict_given_again_after_sending_is_stamped_again(self):
        old = {"pin:S-1": {"v": "ok", "choice": "evidence", "choiceText": "по доказательствам", "sent": 3, "hash": "aaaaaaaaaaaa", "head": "h1"}}
        new = {"pin:S-1": {"v": "ok", "choice": "evidence", "choiceText": "по доказательствам"}}

        stamped = approvals.stamp(old, new, {"pin:S-1": {"hash": "bbbbbbbbbbbb"}}, "h2")["pin:S-1"]

        self.assertEqual((stamped["hash"], stamped["head"]), ("bbbbbbbbbbbb", "h2"))

    def test_note_edit_on_sent_verdict_keeps_stamp(self):
        old = {"D-1": {"v": "bad", "choice": "bad", "note": "не так", "sent": 3, "hash": "aaaaaaaaaaaa", "head": "h1", "at": "2026-11-10T10:00:00"}}
        new = {"D-1": {"v": "bad", "choice": "bad", "note": "не так: код 404", "sent": 3}}

        stamped = approvals.stamp(old, new, {"D-1": {"hash": "bbbbbbbbbbbb"}}, "h2")["D-1"]

        self.assertEqual((stamped["hash"], stamped["head"], stamped["at"]), ("aaaaaaaaaaaa", "h1", "2026-11-10T10:00:00"))

    def test_question_without_sent_from_page_keeps_stamp(self):
        old = {"D-1": {"v": "ask", "choice": "ask", "note": "почему?", "sent": 3, "hash": "aaaaaaaaaaaa", "head": "h1"}}
        new = {"D-1": {"v": "ask", "choice": "ask", "note": "почему?"}}

        self.assertEqual(approvals.stamp(old, new, {"D-1": {"hash": "bbbbbbbbbbbb"}}, "h2")["D-1"]["hash"], "aaaaaaaaaaaa")

    def test_approve_names_pin_verdict_given_on_old_test_bodies(self):
        self.build_task()
        rounds.write_json(self.pack / "verdicts.json", {"pin:S-1-1": {"v": "ok", "choice": "evidence", "sent": 1, "hash": "000000000000"}})

        with contextlib.redirect_stdout(io.StringIO()) as out:
            approvals.main(["--pack", str(self.pack), "--draft", str(self.spec), "--by", "kirill"])

        self.assertEqual(yaml.safe_load((self.spec / "pins.yaml").read_text()), [])
        self.assertIn("Пропущено: S-1-1: оценка дана по прежнему тексту теста — подпиши заново на странице", out.getvalue())
        self.assertNotIn("Устаревшие вердикты", out.getvalue())

    @unittest.skipUnless(shutil.which("node"), "нужен node")
    def test_page_demotes_stale_verdict_and_reports_it_for_saving(self):
        template = (Path(page.__file__).parent / "templates" / "page_template.html").read_text()
        start = template.index("const staleVerdict")
        source = template[start:template.index("\n}\n", template.index("function demoteStale", start)) + 3]
        script = f"""const sourceOf = e => e.claim || {{}};
const entryById = {{ "pin:S-1": {{ claim: {{ verdict_hash: "h2" }} }}, "pin:S-2": {{ claim: {{ verdict_hash: "h2" }} }} }};
const draftItem = () => false, answerOf = () => null;
const verdicts = {{ "pin:S-1": {{ v: "ok", choice: "evidence", sent: 3, hash: "h1" }}, "pin:S-2": {{ v: "ok", choice: "ok", hash: "h2" }} }};
{source}
const demoted = demoteStale();
console.log(JSON.stringify([demoted, verdicts["pin:S-1"], demoteStale(), verdicts["pin:S-2"].v]));"""

        result = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)

        self.assertEqual(result[0], 1)
        self.assertEqual(result[1], {"history": [{"round": 3, "v": "ok", "choice": "evidence", "note": "", "sent": 3, "stale": True}]})
        self.assertEqual(result[2:], [0, "ok"])

    @unittest.skipUnless(shutil.which("node"), "нужен node")
    def test_page_accept_by_evidence_keeps_history_of_demoted_verdict(self):
        template = (Path(page.__file__).parent / "templates" / "page_template.html").read_text()
        start = template.index("function acceptByEvidence")
        source = template[start:template.index("\n}\n", start) + 3]
        script = f"""const history = [{{ round: 3, v: "ok", choice: "evidence", stale: true }}];
const verdicts = {{ "pin:S-1": {{ history }} }};
const byEvidence = () => [{{ id: "pin:S-1" }}, {{ id: "pin:S-2" }}];
let saved = 0;
const saveVerdicts = () => {{ saved += 1; }}, refreshQueue = () => {{}};
{source}
acceptByEvidence();
console.log(JSON.stringify([verdicts, saved]));"""

        result = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)

        self.assertEqual(result[0]["pin:S-1"], {"note": "", "clarify": False, "v": "ok", "choice": "evidence", "choiceText": "по доказательствам",
                                                 "history": [{"round": 3, "v": "ok", "choice": "evidence", "stale": True}]})
        self.assertNotIn("history", result[0]["pin:S-2"])
        self.assertEqual(result[1], 1)

    @unittest.skipUnless(shutil.which("node"), "нужен node")
    def test_page_adopts_chat_verdict_written_past_it_and_does_not_bring_back_one_the_owner_removed(self):
        templates = Path(page.__file__).parent / "templates"
        template = (templates / "page_template.html").read_text()
        cut = lambda start: template[template.index(start):template.index("\n}\n", template.index(start)) + 3]
        script = f"""const {{ chatAdopted, formulationSign }} = require({json.dumps(str(templates / "page_state.js"))});
const verdicts = {{ "S-1": {{ v: "ok", choice: "ok" }} }}, chatSeen = new Set();
const formulation = {{}}, entryById = {{}}, sourceOf = e => e.claim;
const remote = {{ "S-1": {{ v: "ok", choice: "ok" }}, "S-2": {{ v: "ok", choice: "ok", choiceText: "Верно", chat: true, at: "2026-11-20T10:00:00" }} }};
{cut("function adoptChat")}
{cut("function chatBadge")}
const seen = [adoptChat(remote), Object.keys(verdicts), chatBadge({{ id: "S-2" }}), chatBadge({{ id: "S-1" }})];
delete verdicts["S-2"];
seen.push(adoptChat(remote), Object.keys(verdicts));
console.log(JSON.stringify(seen));"""

        result = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)

        self.assertEqual(result, [1, ["S-1", "S-2"], '<span class="badge">подписано в чате</span>', "", 0, ["S-1"]])

    def test_pin_verdict_hash_follows_test_bodies(self):
        item = self.build_task()["pin:S-1-1"]
        changed = {**item, "pin": {**item["pin"], "tests": [{**item["pin"]["tests"][0], "body_hash": "000000000000"}, *item["pin"]["tests"][1:]]}}

        self.assertNotEqual(approvals.verdict_hash(item), item["hash"])
        self.assertNotEqual(approvals.verdict_hash(changed), approvals.verdict_hash(item))

    def test_approve_rejects_stale_verdicts_and_warns_about_unstamped_ones(self):
        items = self.build_task()
        decision = approvals.load_draft(self.spec)["decision"][0]
        rounds.write_json(self.pack / "verdicts.json", {
            "D-1-1": {"v": "bad", "choice": "opt1", "sent": 1, "reply": {"round": 1, "v": "accept"}, "hash": "000000000000"},
            "D-1-2": {"v": "ok", "choice": "opt0"},
            "pin:S-1-1": {"v": "ok", "choice": "ok", "hash": "000000000000"},
            "S-1-1": {"v": "ok", "choice": "ok", "hash": items["S-1-1"]["hash"]}})

        with contextlib.redirect_stdout(io.StringIO()) as out:
            approvals.main(["--pack", str(self.pack), "--draft", str(self.spec), "--by", "kirill"])

        signed = {entry["id"]: entry for entry in yaml.safe_load((self.spec / "approvals.yaml").read_text())}
        self.assertEqual(sorted(signed), ["D-1-2", "S-1-1"])
        self.assertNotEqual(approvals.item_hash("decision", decision), "000000000000")
        self.assertEqual(yaml.safe_load((self.spec / "pins.yaml").read_text()), [])
        self.assertIn("Устаревшие вердикты (1): D-1-1 (подписан по прежнему тексту)", out.getvalue())
        self.assertIn("Пропущено: S-1-1: оценка дана по прежнему тексту теста — подпиши заново на странице", out.getvalue())
        self.assertIn("Предупреждение: вердикты без хэша пункта, применены как есть (1): D-1-2", out.getvalue())

    def test_unstamped_verdict_on_item_with_stale_signature_is_not_applied(self):
        old = {**self.signature("S-1-2", verdict="approved"), "hash": "000000000000"}
        self.sign([old])
        self.build_task()
        rounds.write_json(self.pack / "verdicts.json", {"S-1-2": {"v": "ok", "choice": "ok"}, "S-1-1": {"v": "ok", "choice": "ok"}})

        with contextlib.redirect_stdout(io.StringIO()) as out:
            approvals.main(["--pack", str(self.pack), "--draft", str(self.spec), "--by", "kirill"])

        signed = {entry["id"]: entry for entry in yaml.safe_load((self.spec / "approvals.yaml").read_text())}
        self.assertEqual((signed["S-1-2"], signed["S-1-1"]["verdict"]), (old, "approved"))
        self.assertIn("Устаревшие вердикты (1): S-1-2 (подписан по прежнему тексту)", out.getvalue())
        self.assertIn("применены как есть (1): S-1-1", out.getvalue())

    @unittest.skipUnless(shutil.which("node"), "нужен node")
    def test_page_counts_unstamped_verdict_stale_only_on_item_with_stale_signature(self):
        template = (Path(page.__file__).parent / "templates" / "page_template.html").read_text()
        start = template.index("const staleVerdict")
        source = template[start:template.index("\n};\n", start) + 3]
        script = f"""const sourceOf = e => e.claim || {{}};
const entryById = {{ resign: {{ claim: {{ verdict_hash: "h2", stale: "было" }} }}, fresh: {{ claim: {{ verdict_hash: "h2" }} }} }};
{source}
console.log(JSON.stringify([staleVerdict("resign", {{ v: "ok" }}), staleVerdict("fresh", {{ v: "ok" }}),
  staleVerdict("fresh", {{ v: "ok", hash: "h1" }}), staleVerdict("resign", {{ v: "ok", hash: "h2" }})]));"""

        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout

        self.assertEqual(json.loads(result), [True, False, True, False])

    @unittest.skipUnless(shutil.which("node"), "нужен node")
    def test_page_reopens_signed_decision_until_new_choice_matches_the_signature(self):
        template = (Path(page.__file__).parent / "templates" / "page_template.html").read_text()
        cut = lambda start, end: template[template.index(start):template.index(end, template.index(start))]
        source = "\n".join([cut("const chosenOption", "const proposedOption"), cut("function reopened(id)", "function setProduct"),
                            cut("function historyWith", "function rechoose"), cut("function canReopen", "function moveEntry")])
        script = f"""const DATA = {{ task: true }};
const fork = {{ id: "D-1", kind: "decision", readonly: true, decision: {{ section: "signed", chosen_text: "b: потом", options: [{{ id: "a" }}, {{ id: "b" }}] }} }};
const entryById = {{ "D-1": fork }}, sourceOf = e => e.decision, saveVerdicts = () => {{}}, refreshQueue = () => {{}};
let verdicts = {{ "D-1": {{ v: "bad", choice: "opt1", sent: 4 }} }};
{source}
const seen = [[canReopen(fork), rechoosing("D-1")]];
reopen("D-1");
seen.push([canReopen(fork), rechoosing("D-1"), verdicts["D-1"].history.length]);
verdicts["D-1"] = {{ ...verdicts["D-1"], v: "ok", choice: "opt0" }};
seen.push([rechoosing("D-1")]);
fork.decision.chosen_text = "a: сначала";
seen.push([rechoosing("D-1"), canReopen(fork)]);
verdicts = {{ "D-1": {{ v: "bad", choice: "opt1", sent: 4 }} }};
fork.decision.chosen_text = "b: потом";
reopen("D-1");
unreopen("D-1");
seen.push([verdicts["D-1"], canReopen(fork)]);
console.log(JSON.stringify(seen));"""

        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout

        self.assertEqual(json.loads(result), [[True, False], [False, True, 1], [True], [False, True],
                                              [{"v": "bad", "choice": "opt1", "sent": 4, "note": ""}, True]])

    @unittest.skipUnless(shutil.which("node"), "нужен node")
    def test_page_opens_on_first_queued_item_and_counts_only_the_queue(self):
        template = (Path(page.__file__).parent / "templates" / "page_template.html").read_text()
        start = template.index("const inQueue")
        source = template[start:template.index("\n", template.index("const firstOpen", start))]
        script = f"""const DATA = {{ task: true }};
const filter = {{ phase: null }};
const entries = [{{ id: "pin:S-1", queue: false, phase: "tests" }}, {{ id: "D-35", queue: true, phase: "spec" }}, {{ id: "D-1", readonly: true, phase: "spec" }}];
const reviewed = id => id === "D-1", answerOf = () => null, isGuard = () => false, inGroup = () => false, fixedBlock = null, inFixed = () => false;
const stateOf = e => ({{ queue: !e.readonly && !reviewed(e.id) && !!e.queue }});
let currentId = "pin:S-1";
{source}
const shown = () => entries.filter(inQueue).map(e => e.id);
const fresh = firstOpen();
const afterStale = (currentId = !inQueue(entries[0]) ? firstOpen() : currentId, shown());
console.log(JSON.stringify([fresh, afterStale]));"""

        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout

        self.assertEqual(json.loads(result), ["D-35", ["D-35"]])

    @unittest.skipUnless(shutil.which("node"), "нужен node")
    def test_pin_card_keeps_tests_red_runs_mutations_and_commits_in_one_closed_section(self):
        template = (Path(page.__file__).parent / "templates" / "page_template.html").read_text()
        start = template.index("function paragraphs(e)")
        summary = template.index("function pinSummary")
        source = template[start:template.index("\n}\n", summary) + 3]
        script = f"""const esc = s => String(s ?? ''), withRefs = (text, refs, render) => render(text), draftMode = () => false;
const sourceOf = e => e.claim || {{}}, causeOf = () => '', raisedText = () => '';
const EVIDENCE = {{}}, STATUS = {{}}, MSTATUS = {{}}, SOURCE = {{}};
const plural = (n, one, few, many) => n === 1 ? one : n < 5 ? few : many;
{source}
const test = n => ({{ module: "ok-admin", suite: "RefundSpec", name: "S-1 тест " + n, found: true }});
const mutation = {{ file: "A.scala", old: "a || b", new: "a || !b" }};
const e = {{ kind: "claim", claim: {{ risk: "high", stale: "", pin: {{ tests: [test(1), test(2), test(3)], reds: [{{ how: "assert" }}],
  commits: ["abc1234"], mutations: [mutation, mutation] }} }} }};
console.log(JSON.stringify([paragraphsHtml(e), pinMoreHtml(e)]));"""

        top, more = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)

        self.assertNotIn("тест 1", top)
        self.assertTrue(more.startswith('<details class="pin-more"><summary>Подробности: 3 теста · красный прогон · мутации · коммиты</summary>'))
        self.assertEqual((more.count("S-1 тест"), more.count("Мутация:"), "open" in more.split(">", 1)[0]), (3, 2, False))

    def test_page_gives_items_the_hash_their_verdict_is_bound_to(self):
        items = self.build_task()
        out = self.pack / "page.html"

        subprocess.run([sys.executable, "-m", "sayso.page", "--inputs", str(self.pack), "--head", self.head, "--title", "KO-1",
                        "--out", str(out)], cwd=self.root, capture_output=True, text=True, check=True)

        data = json.loads((out.parent / "data.json").read_text())
        shown = {item["id"]: item["claim"]["verdict_hash"] for item in data["items"] if "claim" in item}
        self.assertEqual(shown["S-1-1"], items["S-1-1"]["hash"])
        self.assertEqual(shown["pin:S-1-1"], approvals.verdict_hash(items["pin:S-1-1"]))
        self.assertEqual(data["decisions"][0]["verdict_hash"], data["decisions"][0]["hash"])


class SlotExperimentTests(TaskFixture):

    def item(self, item_id, flow, scenario, values=None):
        return {"id": item_id, "section": "tests", "phase": "tests", "flow": flow, "scenario": scenario, "claim": "", "pin": {},
                **({"slots": [{"key": key, "label": key, "value": value} for key, value in values.items()]} if values else {})}

    def test_tests_are_ordered_by_flow_then_scenario_when_experiment_runs(self):
        items = [self.item("pin:S-1", "f2", "S-1"), self.item("pin:S-2", "f1", "S-2"), self.item("pin:S-3", "f2", "S-3")]
        spec_order = {"S-1": 0, "S-2": 1, "S-3": 2}

        task_pack.queue_order(items, spec_order, {"f1": 0, "f2": 1})
        by_flow = [item["id"] for item in sorted(items, key=lambda item: item["order"])]
        task_pack.queue_order(items, spec_order)

        self.assertEqual(by_flow, ["pin:S-2", "pin:S-1", "pin:S-3"])
        self.assertEqual([item["id"] for item in sorted(items, key=lambda item: item["order"])], ["pin:S-1", "pin:S-2", "pin:S-3"])

    def test_first_queued_tests_get_variant_b_and_slot_diff_against_previous_in_same_flow(self):
        items = [self.item("pin:S-1", "f1", "S-1", {"who": "admin", "resp": "200"}), self.item("pin:S-2", "f2", "S-2", {"who": "admin", "resp": "200"}),
                 self.item("pin:S-3", "f1", "S-3", {"who": "admin", "resp": "409"}), self.item("pin:S-4", "f1", "S-4")]
        for number, item in enumerate(items):
            item["order"] = number

        task_pack.mark_experiment(items, 2)

        self.assertEqual([item["variant"] for item in items], ["B", "B", "A", "A"])
        self.assertEqual([item.get("slot_diff", "нет слотов") for item in items], [None, None, ["resp"], "нет слотов"])

    def test_task_pack_puts_slots_and_variant_into_pin_items(self):
        slots = self.root / "slots.yaml"
        slots.write_text(yaml.safe_dump({"dimensions": {"who": "Кто", "resp": "→ Ответ"}, "scenarios": {"S-1-1": {"who": "admin", "resp": None}}}, allow_unicode=True, sort_keys=False))

        items = self.build_task("--slots", str(slots), "--experiment", "slots:1")

        self.assertEqual(items["pin:S-1-1"]["slots"], [{"key": "who", "label": "Кто", "value": "admin"}, {"key": "resp", "label": "→ Ответ", "value": "—"}])
        self.assertEqual((items["pin:S-1-1"]["variant"], items["pin:S-1-1"]["slot_diff"]), ("B", None))
        self.assertNotIn("variant", items["pin:S-1-2"])
        self.assertNotIn("variant", self.build_task("--slots", str(slots))["pin:S-1-1"])

    def test_timing_counts_seconds_since_previous_signature_and_drops_long_pauses(self):
        verdicts = {"D-1": {"v": "ok", "at": "2026-11-04T10:00:00"}, "pin:S-1": {"v": "ok", "at": "2026-11-04T10:00:30"},
                    "pin:S-2": {"v": "bad", "at": "2026-11-04T10:01:30"}, "pin:S-3": {"v": "ok", "at": "2026-11-04T10:30:00"},
                    "pin:S-4": {"v": "ask", "at": "2026-11-04T10:30:10"}, "pin:S-5": {"v": "ok", "at": "2026-11-04T10:30:20"}}
        variants = {"pin:S-1": "B", "pin:S-2": "B", "pin:S-3": "A", "pin:S-4": "A", "pin:S-5": "A"}

        seconds, signed = timing.intervals(verdicts, variants)

        self.assertEqual((seconds, signed), ({"B": [30.0, 60.0], "A": [20.0]}, {"B": 2, "A": 2}))
        self.assertIn("B                2           2          45      52", timing.table(seconds, signed))


class TimingTests(unittest.TestCase):

    def test_any_pack_gets_seconds_per_item_type_resigns_and_active_minutes(self):
        verdicts = {"S-1": {"v": "ok", "at": "2026-11-04T10:00:00"}, "D-1": {"v": "ok", "at": "2026-11-04T10:00:40"},
                    "pin:S-1": {"v": "ok", "at": "2026-11-04T10:01:00"}, "verify:c1": {"v": "bad", "at": "2026-11-04T10:01:30"},
                    "S-2": {"v": "ok", "at": "2026-11-04T10:30:00", "history": [{"v": "bad"}]}, "A-1": {"v": "ok", "at": "2026-11-04T10:30:15"},
                    "task:1": {"v": "ask", "at": "2026-11-04T10:30:20"}, "S-3": {"v": "ok", "at": "2026-11-04T10:30:45"}}

        lines = timing.fatigue(verdicts).splitlines()

        self.assertEqual([line.split() for line in lines[1:6]], [["S", "3", "1", "30", "30"], ["D", "1", "1", "40", "40"], ["A", "1", "1", "15", "15"],
                                                                 ["pin", "1", "1", "20", "20"], ["verify", "1", "1", "30", "30"]])
        self.assertEqual(lines[6:], ["Переподписей (пунктов с историей): 1", "Активно: 2 мин"])

    def test_timing_command_works_without_experiment(self):
        with tempfile.TemporaryDirectory() as folder:
            rounds.write_json(Path(folder) / "verdicts.json", {"S-1": {"v": "ok", "at": "2026-11-04T10:00:00"}, "S-2": {"v": "ok", "at": "2026-11-04T10:00:10"}})
            with contextlib.redirect_stdout(io.StringIO()) as out:
                code = timing.main(["--inputs", folder])

        self.assertEqual((code, out.getvalue().splitlines()[1].split()), (0, ["S", "2", "1", "10", "10"]))
        self.assertNotIn("вариант", out.getvalue())


class StaleRejectedPinTests(TaskFixture):

    def test_approved_pin_whose_tests_changed_is_queued_even_if_not_high(self):
        self.sign(self.closed_forks())
        test = self.build_task()["pin:S-1-2"]["pin"]["tests"][0]
        approved = {"scenario": "S-1-2", "test": pin_pack.test_key(test), "body_hash": "000000000000", "by": "anna", "at": "2026-11-01T10:00",
                    "verdict": "approved"}
        (self.spec / "pins.yaml").write_text(yaml.safe_dump([approved], allow_unicode=True))

        item = self.build_task()["pin:S-1-2"]

        self.assertEqual((item["risk"], item["queue"], item["section"], item["pin_reason"]["kind"]), ("medium", True, "tests", "changed"))

    def test_unsigned_pin_that_is_not_high_stays_out_of_queue(self):
        self.sign(self.closed_forks())

        item = self.build_task()["pin:S-1-2"]

        self.assertEqual((item["risk"], item["queue"], item["section"]), ("medium", False, "optional"))

    def test_rejected_pin_whose_tests_changed_is_queued_even_if_not_high(self):
        self.sign(self.closed_forks())
        test = self.build_task()["pin:S-1-2"]["pin"]["tests"][0]
        rejected = {"scenario": "S-1-2", "test": pin_pack.test_key(test), "body_hash": "000000000000", "by": "anna", "at": "2026-11-01T10:00",
                    "verdict": "rejected", "note": "не тот код"}
        (self.spec / "pins.yaml").write_text(yaml.safe_dump([rejected], allow_unicode=True))

        item = self.build_task()["pin:S-1-2"]

        self.assertEqual((item["risk"], item["queue"], item["section"]), ("medium", True, "tests"))
        self.assertEqual(item["stale"], "прежняя подпись: не про это · тесты изменились (anna 2026-11-01T10:00)")


class VerifyRemainderTests(TaskFixture):

    def setUp(self):
        super().setUp()
        self.verify = self.root / "verify"
        self.verify.mkdir()
        (self.verify / "compare.yaml").write_text(yaml.safe_dump({
            "scenarios": [{"id": "S-1-1", "status": "contradicted", "claims": ["c1"], "tests": ["RefundSpec: S-1-1"], "note": "код отвечает 409"},
                          {"id": "S-1-2", "status": "built", "claims": ["c2"]}],
            "claims": [{"id": "c1", "status": "ordered"}, {"id": "c3", "status": "hidden", "note": "сбой — 401"}],
            "decisions": [{"id": "d1", "status": "new", "note": "в спеке нет"}, {"id": "d2", "status": "decided"}],
            "assumptions": [{"id": "a1", "status": "new", "note": "email пустой"}, {"id": "a2", "status": "listed"}]}, allow_unicode=True))
        claim = lambda claim_id: {"id": claim_id, "flow": "f1", "title": f"утверждение {claim_id}", "claim": "текст", "code": [f"{SPEC_FILE}:7"],
                                  "evidence": {"level": "none", "refs": []}, "risk": "high"}
        rounds.write_json(self.verify / "claims.json", {"head": "x", "items": [claim("c1"), claim("c3")]})
        rounds.write_json(self.verify / "decisions.json", {"head": "x", "items": [
            {"id": "d1", "title": "Авария — 401", "decision": "любая ошибка — 401", "alternatives": ["503"], "consequence": "разлогинит",
             "source": "agent", "claims": ["c3"], "assumptions": ["a1"], "code": []}, {"id": "d2", "decision": "x", "source": "agent"}]})
        rounds.write_json(self.verify / "assumptions.json", {"head": "x", "items": [
            {"id": "a1", "system": "Kinoplan", "assumption": "email есть всегда", "status": "unverified", "severity": "medium", "code": []}]})
        rounds.write_json(self.verify / "mutations.json", {"head": "x", "items": [
            {"id": "m1", "file": SPEC_FILE, "old": "a", "new": "b", "status": "survived"}, {"id": "m2", "file": SPEC_FILE, "status": "killed"}]})

    def test_verify_remainder_becomes_check_items_with_their_own_answers(self):
        items = self.build_task("--verify", str(self.verify))
        checks = {item_id: item for item_id, item in items.items() if item.get("phase") == "check"}

        self.assertEqual(sorted(checks), ["verify:S-1-1", "verify:a1", "verify:c3", "verify:d1", "verify:m1"])
        self.assertEqual([checks[item_id]["verify"]["kind"] for item_id in sorted(checks)], ["scenario", "assumption", "hidden", "decision", "mutation"])
        self.assertEqual(checks["verify:S-1-1"]["verify"]["note"], "код делает не то, что заказано: код отвечает 409")
        self.assertEqual((checks["verify:S-1-1"]["then"], checks["verify:S-1-1"]["code"]), ("ответ 200", [f"{SPEC_FILE}:7"]))
        self.assertEqual(checks["verify:c3"]["verify"]["choices"][0], {"v": "ok", "title": "Так и надо — в спеку"})
        self.assertEqual((checks["verify:d1"]["alternatives"], checks["verify:d1"]["claims"]), (["503"], []))
        self.assertTrue(all(item["queue"] and item["section"] == "verify" for item in checks.values()))
        self.assertEqual({item["queue_flow"] for item in checks.values()}, {"verify"})
        self.assertEqual(validate.validate(self.root, self.pack, "HEAD", self.head).errors, [])

    def test_approve_writes_verify_verdicts_apart_from_approvals(self):
        self.build_task("--verify", str(self.verify))
        rounds.write_json(self.pack / "verdicts.json", {"verify:c3": {"v": "ok", "choice": "ok", "choiceText": "Так и надо — в спеку", "at": "2026-11-05T10:00:00"},
                                                        "verify:d1": {"v": "bad", "choice": "own", "note": "503"}, "verify:a1": {"v": "ask", "choice": "ask"}})

        with contextlib.redirect_stdout(io.StringIO()) as out:
            approvals.main(["--pack", str(self.pack), "--draft", str(self.spec), "--by", "kirill"])

        written = yaml.safe_load((self.spec / approvals.VERIFY_FILE).read_text())
        self.assertEqual([(entry["id"], entry["kind"], entry["verdict"], entry.get("note")) for entry in written],
                         [("c3", "hidden", "Так и надо — в спеку", None), ("d1", "decision", "bad", "503")])
        self.assertEqual(written[0]["at"], "2026-11-05T10:00")
        self.assertNotIn("verify:", (self.spec / "approvals.yaml").read_text() if (self.spec / "approvals.yaml").exists() else "")
        self.assertNotIn("такого пункта в черновике нет", out.getvalue())

    @unittest.skipUnless(shutil.which("node"), "нужен node")
    def test_verify_item_gets_its_own_buttons(self):
        template = (Path(page.__file__).parent / "templates" / "page_template.html").read_text()
        start = template.index("const verdictChoices")
        choices = template[start:template.index("];", start) + 2]
        script = f"""const sourceOf = e => e.claim || {{}}, pinMode = () => false, smallEdit = () => false;
{choices}
console.log(JSON.stringify(verdictChoices({{ claim: {{ verify: {{ choices: [{{ v: "ok", title: "Так и надо — в спеку" }}, {{ v: "bad", title: "Не так — переделать" }}] }} }} }})));"""

        result = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)

        self.assertEqual(result, [{"key": "ok", "v": "ok", "title": "Так и надо — в спеку"}, {"key": "bad", "v": "bad", "title": "Не так — переделать"}])


class WeakeningGroupTests(TaskFixture):

    def setUp(self):
        super().setUp()
        self.weakening = self.root / "weakening.json"
        rounds.write_json(self.weakening, {"head": self.head, "base": "x", "items": [
            {"file": SPEC_FILE, "findings": [{"kind": "removed-test", "name": "Возврат / S-1-3 повтор"},
                                             {"kind": "removed-assert", "line": 9, "text": "status shouldBe 409"}], "more": 2},
            {"file": "ok_admin/test/controllers/OldSpec.scala", "findings": [{"kind": "removed-file"}]}]})

    def test_weakened_files_are_items_of_their_own_group_in_the_tests_tab(self):
        items = self.build_task("--weakening", str(self.weakening))
        weak = {item_id: item for item_id, item in items.items() if "weakening" in item}
        flows = json.loads((self.pack / "tour.json").read_text())["flows"]

        self.assertEqual(sorted(weak), ["verify:w1", "verify:w2"])
        first = weak["verify:w1"]
        self.assertEqual((first["phase"], first["queue"], first["queue_flow"], first["code"]), ("tests", True, "weakening", [SPEC_FILE]))
        self.assertEqual(first["weakening"]["lines"], ["удалён тест «Возврат / S-1-3 повтор»", "удалён ассерт, строка 9: status shouldBe 409",
                                                       "и ещё удалённых ассертов: 2"])
        self.assertEqual(first["verify"]["choices"][0], {"v": "ok", "title": "Верно — ослабление оправдано"})
        self.assertEqual((weak["verify:w2"]["code"], weak["verify:w2"]["weakening"]["lines"]), ([], ["файл удалён"]))
        self.assertEqual(flows[-1]["title"], "Что ослабло")
        self.assertIn("Что ослабло: файлов 2", self.output)
        self.assertEqual(validate.validate(self.root, self.pack, "HEAD", self.head).errors, [])

    def test_verdict_on_weakening_goes_to_verify_verdicts_and_rebuild_keeps_the_file(self):
        self.build_task("--weakening", str(self.weakening))
        rounds.write_json(self.pack / "verdicts.json", {"verify:w1": {"v": "ok", "choice": "ok", "choiceText": "Верно — ослабление оправдано"}})

        with contextlib.redirect_stdout(io.StringIO()) as out:
            approvals.main(["--pack", str(self.pack), "--draft", str(self.spec), "--by", "kirill"])

        written = yaml.safe_load((self.spec / approvals.VERIFY_FILE).read_text())
        self.assertEqual([(entry["id"], entry["kind"], entry["verdict"]) for entry in written], [("w1", "weakening", "Верно — ослабление оправдано")])
        self.assertNotIn("такого пункта в черновике нет", out.getvalue())
        saved = yaml.safe_load((self.pack / "pack.yaml").read_text())
        self.assertEqual(saved["weakening"], str(self.weakening.resolve()))
        self.assertIn("--weakening", rebuild.task_args(saved, self.head))

    def test_explained_findings_leave_cards_to_open_files_and_go_to_one_readonly_block_without_renumbering(self):
        renamed = {"kind": "removed-test", "name": "A / старое", "key": "k1", "explained": {"by": "renamed", "why": "переименован в «A / новое»"}}
        rounds.write_json(self.weakening, {"head": self.head, "base": "x", "items": [
            {"file": "ok_admin/test/controllers/ASpec.scala", "findings": [renamed]},
            {"file": SPEC_FILE, "findings": [{**renamed, "key": "k2"},
                                             {"kind": "removed-test", "name": "Возврат / S-1-3 повтор", "key": "k3",
                                              "judge": {"verdict": "lost", "why": "ассерта нет нигде"}}]}]})

        items = self.build_task("--weakening", str(self.weakening))
        weak = {item_id: item for item_id, item in items.items() if "weakening" in item}

        self.assertEqual(sorted(weak), ["verify:w-auto", "verify:w2"])
        self.assertEqual(weak["verify:w2"]["weakening"], {"file": SPEC_FILE,
            "lines": ["удалён тест «Возврат / S-1-3 повтор» — судья: защита потеряна: ассерта нет нигде"],
            "explained": ["удалён тест «A / старое» — переименован в «A / новое»"]})
        block = weak["verify:w-auto"]
        self.assertEqual((block["title"], block["readonly"], block["queue"], block["phase"], block["queue_flow"]),
                         ("Объяснено автоматически: 1", True, False, "tests", "weakening"))
        self.assertEqual(block["weakening"]["explained"], ["ok_admin/test/controllers/ASpec.scala: удалён тест «A / старое» — переименован в «A / новое»"])
        self.assertIn("Что ослабло: файлов 1 (объяснено автоматически находок: 2)", self.output)
        self.assertEqual(validate.validate(self.root, self.pack, "HEAD", self.head).errors, [])

    def test_summary_asks_for_the_judge_while_open_findings_have_no_verdict(self):
        self.build_task("--weakening", str(self.weakening))

        self.assertIn("без вердикта судьи находок 3 — агент sayso:weakening-judge", self.output)


class FlowOrderTests(TaskFixture):

    def test_summary_is_passed_to_items_and_stays_out_of_the_hash(self):
        before = self.build_task()
        scenarios = self.spec / "scenarios.yaml"
        scenarios.write_text(scenarios.read_text().replace("  title: Админ возвращает продажу\n", "  title: Админ возвращает продажу\n  summary: >-\n    Админ\n    возвращает продажу сразу.\n"))

        after = self.build_task()

        self.assertEqual((after["S-1-1"]["summary"], after["pin:S-1-1"]["summary"]), ("Админ возвращает продажу сразу.",) * 2)
        self.assertEqual(after["S-1-1"]["hash"], before["S-1-1"]["hash"])
        self.assertNotIn("summary", after["S-1-2"])

    def test_decision_and_assumption_follow_the_flow_of_their_first_scenario(self):
        items = [{"id": "S-2", "claim": "", "flow": "f2", "assumptions": ["A-1"], "section": "forks"},
                 {"id": "S-1", "claim": "", "flow": "f1", "assumptions": [], "section": "forks"},
                 {"id": "D-1", "decision": "", "claims": ["S-2", "S-1"], "section": "forks"},
                 {"id": "A-1", "assumption": "", "section": "forks"},
                 {"id": "D-2", "decision": "", "claims": [], "section": "forks"},
                 {"id": "pin:S-1", "claim": "", "pin": {}, "scenario": "S-1", "flow": "f1", "section": "tests"}]

        task_pack.queue_order(items, {"S-1": 0, "S-2": 1, "D-1": 2, "D-2": 3, "A-1": 4}, {"f1": 0, "f2": 1})

        self.assertEqual([item["id"] for item in sorted(items, key=lambda item: item["order"])], ["A-1", "S-1", "pin:S-1", "S-2", "D-1", "D-2"])
        self.assertEqual({item["id"]: item["queue_flow"] for item in items}, {"S-2": "f2", "S-1": "f1", "D-1": "f2", "A-1": "f2", "D-2": "", "pin:S-1": "f1"})

    @unittest.skipUnless(shutil.which("node"), "нужен node")
    def test_summary_card_folds_origin_and_scenarios_and_keeps_signature_in_view(self):
        template = (Path(page.__file__).parent / "templates" / "page_template.html").read_text()
        head = template[template.index("const titleBlockHtml"):template.index("function editHtml")]
        script = f"""const esc = s => String(s ?? ''), richText = esc, titleOf = e => e.title, sourceOf = e => e.decision || {{}};
const descHtml = () => '<p>ВОПРОС</p>', scenarioFactsHtml = () => '', signedTextHtml = () => '';
const paragraphs = () => [{{ label: 'Подпись', text: 'было «a»' }}, {{ label: 'Откуда развилка', text: 'решил исполнитель' }}, {{ label: 'Сценарии', text: 'S-1' }}];
const paragraphHtml = list => list.map(p => `<p>${{p.label}}: ${{p.text}}</p>`).join('');
{head}
console.log(JSON.stringify(summaryBodyHtml({{ title: "T", decision: {{ summary: "Одно предложение." }} }})));"""

        html = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)
        folded, shown = html.split("</details>")

        self.assertIn("<p>Откуда развилка: решил исполнитель</p><p>Сценарии: S-1</p>", folded)
        self.assertIn("<p>Подпись: было «a»</p>", shown)
        self.assertNotIn("Откуда развилка", shown)

    @unittest.skipUnless(shutil.which("node"), "нужен node")
    def test_list_shows_flow_headers_rows_with_status_filters_and_steps_over_unsigned(self):
        template = (Path(page.__file__).parent / "templates" / "page_template.html").read_text()
        start = template.index("const queueFlowOf")
        nav = template[start:template.index("function taskFilters", start)]
        head = template[template.index("const titleBlockHtml"):template.index("function editHtml")]
        state = (Path(page.__file__).parent / "templates" / "page_state.js").read_text()
        script = f"""{state}
const DATA = {{ task: true }}, esc = s => String(s ?? ''), richText = esc, flowTitle = {{ f1: "Возврат", f2: "Отмена" }};
const sourceOf = e => e.claim || e.decision || {{}}, titleOf = e => e.title, descHtml = () => '<div class="gwt">ДАНО</div>', scenarioFactsHtml = () => '';
const paragraphsHtml = () => '', signedTextHtml = () => '', paragraphs = () => [], paragraphHtml = () => '';
const reportBroken = err => {{ throw err; }};
const filter = {{ view: "queue", phase: null }}, verdicts = {{}}, currentId = "S-6169-1";
const signed = new Set(["S-6169-1", "S-6169-3"]), unread = new Set(["S-6169-5"]);
const reviewed = id => signed.has(id), unreadAnswer = id => unread.has(id), waitingRound = () => null, answerOf = () => null;
const inGroup = () => false, groupMembers = () => [], fixedBlock = null, inFixed = () => false, inQueue = e => !signed.has(e.id) && e.phase !== "tests", entryById = {{}};
const stateOf = e => signed.has(e.id) ? {{ status: "sent", reason: "✓" }} : unread.has(e.id) ? {{ status: "answered", reason: "ответ" }} : itemState(e, null, []);
const pinMode = e => e.id.startsWith("pin:"), dayMonth = date => date ? date.slice(8, 10) + "." + date.slice(5, 7) : "";
{nav}
{head}
const entries = [
  {{ id: "S-6169-1", phase: "spec", claim: {{ queue_flow: "f1", summary: "Админ возвращает" }} }},
  {{ id: "D-6169-8", kind: "decision", phase: "forks", decision: {{ queue_flow: "f1", options: [{{}}], title: "Доверять?" }}, title: "Доверять?" }},
  {{ id: "S-6169-28", phase: "spec", claim: {{ queue_flow: "f2", stale: "было", section: "resign", resign_at: "2026-11-04T11:11" }}, title: "Чужой кинотеатр" }},
  {{ id: "S-6169-3", phase: "spec", claim: {{ queue_flow: "f2" }}, title: "Без права" }},
  {{ id: "S-6169-5", phase: "spec", claim: {{ queue_flow: "" }}, title: "С ответом" }},
  {{ id: "pin:S-6169-1", phase: "tests", claim: {{ queue_flow: "f1", locked: true, pin_reason: {{ kind: "first" }} }}, title: "Тест" }}];
const pins = [{{ kind: "first" }}, {{ kind: "changed", at: "2026-11-05T09:00" }}, {{ kind: "rejected", at: "2026-11-04T17:58" }}]
  .map((reason, n) => ({{ id: "pin:S-6169-2" + n, phase: "tests", claim: {{ queue_flow: "f1", pin_reason: reason }}, title: "Тест " + n }}));
entries.filter(inQueue).forEach(e => seenInQueue.add(e.id)); seenInQueue.add("S-6169-1");
const queue = entries.filter(e => listed(e)).map(e => e.id);
const all = entries.filter(e => listed(e, "all")).length, tests = entries.filter(e => listed(e, "tests")).map(e => e.id);
const step = [stepId(queue, "S-6169-1", 1, id => !reviewed(id)), stepId(queue, "S-6169-28", 1, id => !reviewed(id)), stepId(queue, "S-6169-5", 1, id => !reviewed(id))];
const withSummary = {{ title: "Короткий заголовок", claim: {{ summary: "Одно живое предложение." }} }};
console.log(JSON.stringify([listHtml(entries.filter(e => listed(e))), queue, all, tests, step, rowStatus(entries[5]).text + " | " + rowStatus(entries[5]).title, pins.map(e => rowStatus(e).text), listHtml(pins.slice(0, 1)), flowName(""),
  titleBlockHtml(withSummary), summaryBodyHtml(withSummary), titleBlockHtml({{ title: "Заголовок", claim: {{}} }})]));"""

        html, queue, all_count, tests, steps, locked, reasons, pin_row, general, title, body, plain = json.loads(
            subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)

        self.assertEqual(queue, ["S-6169-1", "D-6169-8", "S-6169-28", "S-6169-5"])
        self.assertEqual((all_count, tests, locked), (6, ["pin:S-6169-1"], "заблок. | заблок. · первый раз"))
        self.assertEqual(steps, ["D-6169-8", "S-6169-5", None])
        self.assertEqual([part.split("</div>")[0] for part in html.split('<div class="l-flow">')[1:]], ["Возврат", "Отмена", "Общее"])
        self.assertIn('class="l-row done current" data-item="S-6169-1" title="S-6169-1"><span class="l-id">S-1</span><span class="l-text">Админ возвращает</span><span class="l-st" title="✓">✓</span>', html)
        self.assertIn('<span class="l-text">Доверять?</span><span class="l-st" title="ждёт выбора">ждёт выбора</span>', html)
        self.assertIn('>текст изменён после подписи 04.11</span>', html)
        self.assertEqual(reasons, ["первый раз", "тесты изменились после подписи 05.11", "прежняя подпись: не про это"])
        self.assertIn('<span class="l-id">S-20</span><span class="l-text"><span class="l-tag">тест</span>Тест 0</span>', pin_row)
        self.assertIn('class="l-row answer', html)
        self.assertEqual(general, "Общее")
        self.assertEqual(title, '<p class="c-summary">Одно живое предложение.</p><p class="c-title-small">Короткий заголовок</p>')
        self.assertTrue(body.startswith('<details class="gwt-more"><summary>Полный текст (подписывается он)</summary><div class="gwt">ДАНО</div>'))
        self.assertEqual(plain, "<h1>Заголовок</h1>")


class UnreadAnswerTests(unittest.TestCase):

    @unittest.skipUnless(shutil.which("node"), "нужен node")
    def test_answer_is_unread_until_its_card_is_opened_and_a_new_round_is_unread_again(self):
        templates = Path(page.__file__).parent / "templates"
        template = (templates / "page_template.html").read_text()
        start = template.index("const readAnswers")
        source = template[start:template.index("\n}\n", template.index("function markRead")) + 3]
        script = (templates / "page_state.js").read_text() + f"""let saved = null;
const store = {{ get: () => null, set: (key, value) => {{ saved = [key, value]; }} }};
let round = 2;
const answers = {{ "S-1": "answered", "S-3": "answered", "D-1": "answered", "D-2": "needs-owner", "D-3": "disagree", "task:1": "answered" }};
const answerOf = id => answers[id] ? {{ round: id === "S-1" ? round : 1, status: answers[id] }} : null;
const entryById = {{ "S-3": {{ kind: "claim" }}, "D-1": {{ kind: "decision" }}, "D-2": {{ kind: "decision" }}, "D-3": {{ kind: "decision" }} }};
const server = {{ rounds: [{{ round: 1, request: {{ items: [{{ id: "S-3", verdict: "bad" }}, {{ id: "D-1", verdict: "bad" }}, {{ id: "D-2", verdict: "bad" }}, {{ id: "D-3", verdict: "bad" }}] }} }},
  {{ round: 2, request: {{ kind: "question", items: [{{ id: "S-1", verdict: "ask" }}] }} }}, {{ round: 3, request: {{ items: [{{ id: "S-1", verdict: "ask" }}] }} }}] }};
{source}
const result = [unreadAnswer("S-1"), unreadAnswer("S-2")];
markRead("S-1"); result.push(unreadAnswer("S-1"), saved);
round = 3; result.push(unreadAnswer("S-1"));
result.push(["S-3", "D-1", "D-2", "D-3", "task:1"].map(unreadAnswer));
console.log(JSON.stringify(result));"""

        result = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)

        self.assertEqual(result, [True, False, False, ["read", ["S-1:2"]], True, [False, True, True, True, True]])


class ProductQuestionTests(TaskFixture):

    def setUp(self):
        super().setUp()
        self.d1 = self.signature("D-1-1", chosen="b", chosen_via="manual", provisional=True, question="нужно ли письмо?")
        self.d2 = self.signature("D-1-2", chosen="a", chosen_via="recommendation", provisional=True, question="устроит ли?")
        self.sign([self.d1, self.d2])
        (self.spec / approvals.PRODUCT_FILE).write_text(yaml.safe_dump([{"id": "D-1-2", "status": "asked", "asked_at": "2026-11-05"}]))

    def products(self):
        self.build_task()
        return {item["id"]: item for item in json.loads((self.pack / approvals.PRODUCT_PACK).read_text())["items"]}

    def test_provisional_signatures_with_question_become_product_items_with_status(self):
        products = self.products()

        self.assertEqual(products["D-1-1"], {"id": "D-1-1", "title": "Ответ при недоступном Redis", "summary": "", "chosen": "b: 503",
                                             "question": "нужно ли письмо?", "status": "open",
                                             "signature": {"hash": self.d1["hash"], "chosen": "b"}})
        self.assertEqual((products["D-1-2"]["status"], products["D-1-2"]["asked_at"]), ("asked", "2026-11-05"))
        self.assertNotIn("product:D-1-1", self.build_task())

    def test_approve_writes_statuses_and_clears_provisional_of_confirmed_question_and_takes_new_choice_of_rechosen(self):
        self.products()
        rounds.write_json(self.pack / "verdicts.json", {
            "product:D-1-1": {"status": "closed", "resolution": "confirmed", "closed_at": "2026-11-06", "note": "да, всегда"},
            "product:D-1-2": {"status": "closed", "resolution": "rechosen", "closed_at": "2026-11-06"},
            "D-1-2": {"v": "bad", "choice": "opt1"}})

        with contextlib.redirect_stdout(io.StringIO()):
            approvals.main(["--pack", str(self.pack), "--draft", str(self.spec), "--by", "kirill"])

        signed = {entry["id"]: entry for entry in yaml.safe_load((self.spec / "approvals.yaml").read_text())}
        records = {record["id"]: record for record in yaml.safe_load((self.spec / approvals.PRODUCT_FILE).read_text())}
        self.assertEqual(signed["D-1-1"], {key: value for key, value in self.d1.items() if key not in ("provisional", "question")})
        self.assertEqual((signed["D-1-2"]["chosen"], "provisional" in signed["D-1-2"]), ("b", False))
        self.assertEqual(records["D-1-1"], {"id": "D-1-1", "status": "closed", "closed_at": "2026-11-06", "resolution": "confirmed",
                                            "note": "да, всегда", "question": "нужно ли письмо?",
                                            "signature": {"hash": self.d1["hash"], "chosen": "b"}})
        self.assertEqual((records["D-1-2"]["resolution"], records["D-1-2"]["question"]), ("rechosen", "устроит ли?"))

    def test_approve_takes_new_choice_of_signed_decision_reopened_by_owner(self):
        self.products()
        rounds.write_json(self.pack / "verdicts.json", {"D-1-2": {"v": "bad", "choice": "opt1", "reopened": True, "history": [{"round": 0, "v": "ok", "choice": "opt0"}]}})

        with contextlib.redirect_stdout(io.StringIO()):
            approvals.main(["--pack", str(self.pack), "--draft", str(self.spec), "--by", "kirill"])

        signed = {entry["id"]: entry for entry in yaml.safe_load((self.spec / "approvals.yaml").read_text())}
        self.assertEqual((signed["D-1-2"]["chosen"], signed["D-1-2"]["rechosen"]), ("b", True))

    def test_approve_keeps_signed_decision_with_a_verdict_that_was_not_reopened(self):
        self.products()
        rounds.write_json(self.pack / "verdicts.json", {"D-1-2": {"v": "bad", "choice": "opt1"}})

        with contextlib.redirect_stdout(io.StringIO()):
            approvals.main(["--pack", str(self.pack), "--draft", str(self.spec), "--by", "kirill"])

        self.assertEqual(yaml.safe_load((self.spec / "approvals.yaml").read_text()), [self.d1, self.d2])

    def test_approve_ignores_task_questions(self):
        self.products()
        rounds.write_json(self.pack / "verdicts.json", {"task:1": {"v": "ask", "choice": "ask", "note": "почему?", "sent": 1}})

        with contextlib.redirect_stdout(io.StringIO()) as out:
            approvals.main(["--pack", str(self.pack), "--draft", str(self.spec), "--by", "kirill"])

        self.assertEqual(yaml.safe_load((self.spec / "approvals.yaml").read_text()), [self.d1, self.d2])
        self.assertNotIn("task:1", out.getvalue())

    @unittest.skipUnless(shutil.which("node"), "нужен node")
    def test_task_questions_answers_and_work_rounds_form_one_stream_oldest_first_with_one_box_below(self):
        template = (Path(page.__file__).parent / "templates" / "page_template.html").read_text()
        start = template.index("const TASK = ")
        source = template[start:template.index("const PRODUCT = ", start)]
        state = (Path(page.__file__).parent / "templates" / "page_state.js").read_text()
        script = f"""{state}
const verdicts = {{ "task:1": {{ v: "ask", note: "Почему одна точка?", sent: 1, asked_at: "2026-11-05T10:00" }},
  "task:2": {{ v: "ask", note: "Что с письмами?", sent: 2, asked_at: "2026-11-05T11:00" }},
  "task:3": {{ v: "ask", note: "А партнёрам?", sent: 3, asked_at: "2026-11-05T12:00", parent: "task:2", followup_of: 2 }},
  "task:4": {{ v: "ask", note: "А кассе?", sent: 4, asked_at: "2026-11-05T13:00", parent: "task:3", followup_of: 3 }},
  "task:5": {{ v: "ask", note: "Кому именно?", sent: 5, asked_at: "2026-11-05T09:00" }}, "D-1": {{ v: "ok" }} }};
const answer = (round, id, text) => ({{ round, request: {{ items: [{{ id }}] }}, response: {{ items: [{{ id, status: "answered", text }}] }} }});
const server = {{ rounds: [answer(1, "task:1", "Так решили."), answer(2, "task:2", "Не шлём."), answer(3, "task:3", "Тоже одна."), answer(4, "task:4", "И кассе."),
  {{ round: 5, request: {{ items: [{{ id: "task:5" }}] }}, response: null }},
  {{ round: 6, request: {{ kind: "implement", items: [], note: "Без миграций", created: "2026-11-05T12:30:00+00:00" }}, response: {{ status: "fixed", items: [], note: "Сделано." }} }}] }};
const esc = s => String(s ?? ''), richText = esc, ASTATUS = {{ answered: "Ответ" }}, actionsHtml = answer => (answer.actions || []).map(a => `[${{a.id}}]`).join('');
const els = {{}}, $ = id => (els[id] ||= {{}}), eachSafe = (list, idOf, render) => list.map(render).join(''), readAnswers = new Set(), store = {{ set() {{}} }};
{source}
server.rounds[3].response.items[0].actions = [{{ kind: "open", id: "D-1-4" }}];
taskFresh.add("task:4");
taskView();
console.log(JSON.stringify(els["code-pane"].innerHTML));"""

        html = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)

        order = ["Кому именно?", "отправлен, ждёт ответа", "Почему одна точка?", "Так решили.", "Что с письмами?", "Не шлём.",
                 "А партнёрам?", "Тоже одна.", "Без миграций", "Агент · работа по раунду 6", "Сделано.", "А кассе?", "И кассе.", 'id="task-question"']
        self.assertEqual([html.index(text) for text in order], sorted(html.index(text) for text in order))
        self.assertEqual((html.count('class="msg you"'), html.count('id="task-question"')), (6, 1))
        self.assertIn("Ты · вопрос 5 · 2026-11-05 09:00", html)
        self.assertIn("Ты · что учесть · 2026-11-05 12:30", html)
        self.assertIn('data-wait="5"', html)
        self.assertIn('class="msg agent answered unread"', html)
        self.assertIn("[D-1-4]", html)
        self.assertNotIn("Обсуждение", html)
        self.assertNotIn("Продолжить", html)

    @unittest.skipUnless(shutil.which("node"), "нужен node")
    def test_waiting_question_lists_what_the_responder_is_doing_on_its_round(self):
        template = (Path(page.__file__).parent / "templates" / "page_template.html").read_text()
        start = template.index("const TASK = ")
        source = template[start:template.index("function taskView", start)]
        state = (Path(page.__file__).parent / "templates" / "page_state.js").read_text()
        since = "2026-11-05T10:00:00Z"
        script = f"""{state}
const verdicts = {{ "task:1": {{ v: "ask", note: "Почему одна точка?", sent: 1, asked_at: "2026-11-05T10:00" }} }};
const server = {{ rounds: [{{ round: 1, request: {{ kind: "question", items: [{{ id: "task:1" }}] }}, response: null }}],
  respond: {{ running: true, claim: {{ round: 1, kind: "question", since: "{since}" }},
    progress: {{ steps: 2, last: "читает A.scala", recent: ["ищет refund", "читает A.scala"] }} }} }};
const esc = s => String(s ?? ''), richText = esc, ASTATUS = {{}}, actionsHtml = () => '';
{source}
console.log(JSON.stringify(taskMessagesHtml("task:1")));"""

        html = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)

        self.assertRegex(html, r"Ответчик разбирает вопрос 1 · \d+ мин · читает A\.scala")
        self.assertIn('<span class="o-sub">ищет refund<br>читает A.scala</span>', html)

    @unittest.skipUnless(shutil.which("node"), "нужен node")
    def test_open_action_on_a_fork_shows_its_choice_or_that_it_waits(self):
        template = (Path(page.__file__).parent / "templates" / "page_template.html").read_text()
        cut = lambda start, stop: template[template.index(start):template.index(stop, template.index(start))]
        script = f"""const esc = s => String(s ?? ''), scopeEntries = () => [];
const fork = (chosen_text, title) => ({{ kind: "decision", decision: {{ chosen_text, options: [{{ id: "a", title }}, {{ id: "b", title: "Обходить" }}] }} }});
const entryById = {{ "D-1-1": fork("a: Красное", "Красное при праве обхода"), "D-1-2": fork("", "Красное"), "S-1-1": {{ kind: "claim", claim: {{}} }} }}, verdicts = {{}};
{cut("const chosenOption", "const stateOf")}
{cut("const optionTitle", "function choiceStatus")}
{cut("const shownActions", "function chooseFor")}
console.log(actionsHtml({{ actions: [{{ kind: "open", id: "D-1-1", label: "Красное при праве обхода" }}, {{ kind: "open", id: "D-1-2" }}, {{ kind: "open", id: "S-1-1" }}, {{ kind: "open", id: "S-1-9" }}] }}, "S-1-9"));"""

        html = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout

        self.assertIn(">Перейти: Красное при праве обхода · выбрано: a «Красное при праве обхода» →</button>", html)
        self.assertIn(">Открыть D-1-2 · ждёт выбора →</button>", html)
        self.assertIn(">Открыть S-1-1 →</button>", html)
        self.assertNotIn("c-opt", html)
        self.assertNotIn("S-1-9", html)

    @unittest.skipUnless(shutil.which("node"), "нужен node")
    def test_signed_fork_does_not_hold_its_scenario_until_the_owner_changes_the_choice(self):
        folder = Path(page.__file__).parent / "templates"
        template = (folder / "page_template.html").read_text()
        start = template.index("const chosenOption")
        source = template[start:template.index("const reviewed", start)]
        state = (folder / "page_state.js").read_text()
        script = f"""{state}
const fork = {{ id: "D-1-1", kind: "decision", readonly: true,
  decision: {{ chosen_text: "a: Уже подписано", options: [{{ id: "a" }}, {{ id: "b" }}], claims: ["S-1-1"] }} }};
const scenario = {{ id: "S-1-1", kind: "claim", claim: {{ mode: "draft", queue: true, queue_state: "queued",
  requires: {{ decision: fork.id, option: "a" }} }} }};
const entryById = {{ [fork.id]: fork }}, decisionEntries = [fork], sourceOf = e => e.claim || e.decision;
const verdicts = {{ [fork.id]: {{ v: "ok", choice: "opt0" }} }}, server = {{ rounds: [] }};
const inGroup = () => false;
let choosing = false;
const rechoosing = id => id === fork.id && choosing;
{source}
const signed = stateOf(scenario);
verdicts[fork.id].choice = "opt1";
const outdated = stateOf(scenario);
choosing = true;
const rewrite = pendingRewrites(fork);
const affected = {{ ...scenario, claim: {{ ...scenario.claim, requires: undefined }} }};
console.log(JSON.stringify([signed, outdated, rewrite, stateOf(affected)]));"""

        signed, outdated, rewrite, held = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)

        self.assertEqual((signed["status"], signed["queue"]), ("unsigned", True))
        self.assertEqual((outdated["status"], outdated["queue"]), ("unsigned", True))
        self.assertEqual(rewrite, {"decision": "D-1-1", "option": "b", "ids": ["S-1-1"]})
        self.assertEqual((held["status"], held["queue"]), ("held", False))

    @unittest.skipUnless(shutil.which("node"), "нужен node")
    def test_closed_question_keeps_an_editable_note_and_can_be_reopened(self):
        template = (Path(page.__file__).parent / "templates" / "page_template.html").read_text()
        start = template.index("const PRODUCT = ")
        source = template[start:template.index("function productView", start)]
        act = template[template.index("function productAct"):template.index("\n}\n", template.index("function productAct")) + 3]
        script = f"""const DATA = {{ product: [{{ id: "D-1", title: "Письмо", chosen: "b", question: "нужно ли?", status: "closed", resolution: "confirmed", closed_at: "2026-11-05" }}] }};
const verdicts = {{}}, esc = s => String(s ?? ''), richText = esc, saveVerdicts = () => {{}}, refreshQueue = () => {{}}, openEntry = () => {{}}, threadHtml = () => '';
{source}
{act}
const closed = productCardHtml(DATA.product[0]);
setProduct("D-1", {{ note: "да, всегда" }});
productAct("D-1", "reopen");
console.log(JSON.stringify([closed, verdicts["product:D-1"], productCardHtml(DATA.product[0]).includes('data-product-act="asked"')]));"""

        closed, state, reopened = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)

        self.assertIn("закрыт: выбор подтверждён · 05.11", closed)
        self.assertIn('data-product-act="reopen"', closed)
        self.assertNotIn('data-product-act="confirmed"', closed)
        self.assertIn('<textarea data-product-note="D-1"', closed)
        self.assertNotIn("disabled", closed)
        self.assertEqual((state["status"], state["note"], state["resolution"], state["closed_at"]), ("open", "да, всегда", None, None))
        self.assertTrue(reopened)

    @unittest.skipUnless(shutil.which("node"), "нужен node")
    def test_product_notes_go_into_the_batch_until_sent_and_again_after_a_change(self):
        template = (Path(page.__file__).parent / "templates" / "page_template.html").read_text()
        start = template.index("const PRODUCT = ")
        source = template[start:template.index("function productView", start)] + template[template.index("const productDrafts"):template.index("function productAsk")]
        script = f"""const DATA = {{ product: [{{ id: "D-1", title: "Письмо", question: "нужно ли?", status: "closed", resolution: "confirmed" }},
  {{ id: "D-2", title: "Бар", question: "устроит?", status: "open" }}, {{ id: "D-3", title: "Срок", question: "так?", status: "open" }},
  {{ id: "D-4", title: "Карта", question: "диалог?", status: "asked" }},
  {{ id: "D-5", title: "Чек", question: "разрешён?", status: "closed", resolution: "confirmed", note: "ответ сохранён в спеке" }}] }};
const verdicts = {{ "product:D-1": {{ note: "проверь письмо" }}, "product:D-2": {{ note: "  " }}, "product:D-3": {{ note: "уже ушло", sent: 3, sent_note: "уже ушло" }},
  "product:D-4": {{ note: "новый текст", sent: 3, sent_note: "старый текст" }} }};
const esc = s => String(s ?? ''), richText = esc, saveVerdicts = () => {{}}, threadHtml = () => '';
{source}
const drafts = productDrafts().map(e => e.id), payload = productPayload(productDrafts()[0]);
markProductSent("product:D-1", 7);
const after = productDrafts().map(e => e.id);
setProduct("D-5", {{ note: "уточни сохранённый ответ" }});
const edited = productDrafts().map(e => e.id);
markProductSent("product:D-5", 7);
console.log(JSON.stringify([drafts, payload, after, verdicts["product:D-1"], edited, productDrafts().map(e => e.id)]));"""

        drafts, payload, after, sent, edited, sent_edit = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)

        self.assertEqual(drafts, ["product:D-1", "product:D-4"])
        self.assertEqual(payload, {"id": "product:D-1", "kind": "product", "title": "Письмо", "text": "нужно ли?", "note": "проверь письмо",
                                   "status": "closed", "resolution": "confirmed"})
        self.assertEqual((after, sent["sent"], sent["sent_note"]), (["product:D-4"], 7, "проверь письмо"))
        self.assertEqual(edited, ["product:D-4", "product:D-5"])
        self.assertEqual(sent_edit, ["product:D-4"])
        request = {"items": [payload]}
        self.assertEqual(rounds.check_response(request, {"items": [{"id": "product:D-1", "status": "answered", "text": "Письмо шлёт Kinoplan."}]}), [])

    def test_questions_prints_only_open_and_asked_ones(self):
        draft = approvals.load_draft(self.spec)
        closed = {"status": "closed", "question": self.d1["question"], "resolution": "confirmed",
                  "signature": approvals.product_signature(self.d1)}

        text = questions.render(draft, [self.d1, self.d2, {**self.d1, "id": "D-1-9"}], {"D-1-2": {"status": "asked"}, "D-1-9": closed})

        self.assertIn("**D-1-1 Ответ при недоступном Redis** — выбрано: b: 503", text)
        self.assertIn("**D-1-2 Блокирующая развилка** (задан)", text)
        self.assertNotIn("D-1-9", text)

    def test_questions_prints_new_question_after_prior_confirmation(self):
        draft = approvals.load_draft(self.spec)
        previous = {"status": "closed", "resolution": "confirmed", "question": self.d1["question"],
                    "signature": approvals.product_signature(self.d1)}

        text = questions.render(draft, [{**self.d1, "question": "какое письмо отправлять?"}], {"D-1-1": previous})

        self.assertIn("какое письмо отправлять?", text)

    def test_old_asked_verdict_keeps_product_question_closed_until_explicitly_reopened(self):
        self.products()
        previous = {"id": "D-1-1", "status": "closed", "closed_at": "2026-11-06", "resolution": "confirmed",
                    "question": self.d1["question"], "signature": approvals.product_signature(self.d1)}
        (self.spec / approvals.PRODUCT_FILE).write_text(yaml.safe_dump([previous]))
        verdict = {"status": "asked", "asked_at": "2026-11-05", "question": self.d1["question"],
                   "signature": approvals.product_signature(self.d1)}
        rounds.write_json(self.pack / "verdicts.json", {"product:D-1-1": verdict})

        self.assertEqual(approvals.product_records(self.pack, self.spec, [self.d1]), [previous])

        rounds.write_json(self.pack / "verdicts.json", {"product:D-1-1": {**verdict, "status": "open", "reopened_from": "2026-11-06"}})

        self.assertEqual(approvals.product_records(self.pack, self.spec, [self.d1])[0]["status"], "open")

    @unittest.skipUnless(shutil.which("node"), "нужен node")
    def test_product_list_shows_buttons_for_open_questions_and_copies_only_open_ones(self):
        template = (Path(page.__file__).parent / "templates" / "page_template.html").read_text()
        start = template.index("const PRODUCT = ")
        source = template[start:template.index("function productView", start)]
        script = f"""const DATA = {{ product: [{{ id: "D-1", title: "Письмо", chosen: "b", question: "нужно ли?", status: "open" }},
  {{ id: "D-2", title: "Бар", chosen: "a", question: "устроит?", status: "asked", asked_at: "2026-11-05" }},
  {{ id: "D-3", title: "Срок", chosen: "a", question: "так?", status: "closed", resolution: "withdrawn" }}] }};
const verdicts = {{}}, esc = s => String(s ?? ''), richText = esc, saveVerdicts = () => {{}}, threadHtml = e => `<div class="thread" data-for="${{e.id}}"></div>`;
{source}
const cards = DATA.product.map(productCardHtml);
console.log(JSON.stringify([cards.map(card => (card.match(/data-product-act/g) || []).length), cards.map(card => card.match(/class="p-status [a-z]+">([^<]+)/)[1]), productPlain(),
  cards.map(card => card.includes('data-product-ask=') && card.includes('data-for="product:'))]));"""

        buttons, statuses, plain, asks = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)

        self.assertEqual(buttons, [4, 4, 1])
        self.assertEqual(asks, [True, True, True])
        self.assertEqual(statuses, ["открыт", "задан 05.11", "закрыт: снят"])
        self.assertEqual(plain, "D-1 · Письмо · выбрано: b · вопрос: нужно ли?\nD-2 · Бар · выбрано: a · вопрос: устроит?")


class GroupSigningTests(TaskFixture):

    def test_unsigned_medium_low_and_guard_scenarios_form_one_group_counted_once(self):
        items = self.build_task()

        self.assertEqual(({item_id for item_id, item in items.items() if item.get("group")}), {"S-1-2"})
        self.assertNotIn("group", items["S-1-1"])
        self.assertEqual(json.loads((self.pack / "pack.json").read_text())["total"], 4)

    def test_group_verdict_is_signed_with_chosen_via_group(self):
        self.build_task()
        rounds.write_json(self.pack / "verdicts.json", {"S-1-2": {"v": "ok", "choice": "group", "choiceText": "подписано группой"}})

        with contextlib.redirect_stdout(io.StringIO()) as out:
            approvals.main(["--pack", str(self.pack), "--draft", str(self.spec), "--by", "kirill"])

        signed = {entry["id"]: entry for entry in yaml.safe_load((self.spec / "approvals.yaml").read_text())}
        self.assertEqual((signed["S-1-2"]["verdict"], signed["S-1-2"]["chosen_via"]), ("approved", "group"))
        self.assertNotIn("больше не guard", out.getvalue())

    def test_answer_actions_are_checked_against_the_pack(self):
        items = self.build_task()
        request = {"items": [{"id": "D-1-1"}]}
        answer = lambda *actions: {"items": [{"id": "D-1-1", "status": "answered", "text": "см. D-1-2", "actions": list(actions)}]}

        self.assertEqual(rounds.check_response(request, answer({"kind": "choose", "id": "D-1-2", "choice": "b"}, {"kind": "open", "id": "S-1-1"}), items), [])
        self.assertEqual(rounds.check_response(request, answer({"kind": "choose", "id": "D-1-2", "choice": "z"}, {"kind": "open", "id": "S-9"},
                                                               {"kind": "drop", "id": "S-1-1"}), items),
                         ["D-1-1: в D-1-2 нет варианта 'z'", "D-1-1: действие на S-9, а такого пункта в пакете нет",
                          "D-1-1: действие 'drop', ожидается одно из ['amend', 'choose', 'open']"])

    @unittest.skipUnless(shutil.which("node"), "нужен node")
    def test_answer_shows_action_buttons_and_links_item_ids(self):
        template = (Path(page.__file__).parent / "templates" / "page_template.html").read_text()
        start = template.index("const ITEM_ID")
        source = template[start:template.index("function chooseFor", start)]
        refs = template[template.index("const escapeRe"):template.index("function scenarioFactsHtml")]
        script = f"""const esc = s => String(s ?? ''), refTitle = () => '', entryById = {{ "D-6169-56": {{}}, "S-6169-125": {{}} }};
{refs}
{source}
console.log(JSON.stringify([answerText("Выбери c в D-6169-56, сценарий S-6169-125 и S-6169-999 уже нет."),
  actionsHtml({{ actions: [{{ kind: "choose", id: "D-6169-56", choice: "c", label: "Выбрать в D-56 вариант c" }}, {{ kind: "open", id: "S-6169-125" }}] }})]));"""

        text, actions = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)

        self.assertIn('data-ref="D-6169-56">D-6169-56</button>', text)
        self.assertIn('data-ref="S-6169-125"', text)
        self.assertNotIn('data-ref="S-6169-999"', text)
        self.assertIn('data-act-choose="D-6169-56" data-act-choice="c" data-act-source="">Выбрать в D-56 вариант c</button>', actions)
        self.assertIn('data-ref="S-6169-125">Открыть S-6169-125 →</button>', actions)


class DecidedSummaryTests(TaskFixture):

    def setUp(self):
        super().setUp()
        self.sign([self.signature("S-1-1", verdict="approved"),
                   self.signature("D-1-1", chosen="b", chosen_via="manual", provisional=True, question="точно?")])

    def test_summary_lists_signed_items_by_flow_with_chosen_option_and_waiting_ones(self):
        self.build_task()
        decided = json.loads((self.pack / "decided.json").read_text())

        flows = {section["title"]: section for section in decided["flows"]}
        main = flows["Возврат из админки"]
        self.assertEqual(decided["count"], 2)
        self.assertEqual([line["id"] for line in main["scenarios"]], ["S-1-1"])
        self.assertEqual((main["decisions"][0]["chosen"], main["decisions"][0]["product"]), ("b: 503", True))
        self.assertEqual(main["waiting"], ["S-1-2"])
        self.assertEqual(flows["Общее"]["waiting"], ["D-1-2"])
        self.assertIn("- D-1-1 → b: 503. Ответ при недоступном Redis _(вопрос продукту)_", decided["markdown"])
        self.assertIn("- ждут решения: S-1-2", decided["markdown"])

    def test_cards_get_related_signed_items_and_signed_decisions_their_choice(self):
        items = self.build_task()

        self.assertEqual(items["S-1-1"]["related"], ["D-1-1"])
        self.assertEqual(items["S-1-2"]["related"], ["S-1-1"])
        self.assertEqual(items["pin:S-1-1"]["related"], ["D-1-1"])
        self.assertEqual(items["D-1-1"]["chosen_text"], "b: 503")
        self.assertEqual(items["D-1-1"]["related"], ["S-1-1"])

    @unittest.skipUnless(shutil.which("node"), "нужен node")
    def test_related_block_is_one_folded_line_of_decisions_and_opens_into_the_list(self):
        template = (Path(page.__file__).parent / "templates" / "page_template.html").read_text()
        start = template.index("const idLink")
        source = template[start:template.index("function decidedView", start)] + template[template.index("function relatedHtml"):template.index("\n}\n", template.index("function relatedHtml")) + 3]
        script = f"""const esc = s => String(s ?? ''), richText = esc, titleOf = e => e.title, sourceOf = e => e.claim || e.decision || {{}}, refTitle = () => '';
const entryById = {{ "D-1": {{ kind: "decision", title: "Граница", decision: {{ summary: "Возврат до сборки.", chosen_text: "a: до сборки" }} }} }};
for (let n = 1; n <= 7; n++) entryById["S-" + n] = {{ title: "Сценарий " + n, claim: {{}} }};
{source}
const e = {{ claim: {{ related: ["D-1", "S-1", "S-2", "S-3", "S-4", "S-5", "S-6", "S-7", "S-9"] }} }};
console.log(JSON.stringify([relatedHtml(e), relatedHtml({{ claim: {{}} }}), relatedHtml({{ claim: {{ related: ["S-1", "S-2"] }} }})]));"""

        html, empty, scenarios_only = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)
        shown, folded = html.split("<details>")

        self.assertTrue(html.startswith('<details class="related"><summary>Связано: D-1 (a) · ещё 7</summary>'))
        self.assertIn('data-ref="D-1">D-1</button> · Возврат до сборки. · <span class="d-chosen">выбрано: a: до сборки</span>', shown)
        self.assertEqual((shown.count("<li>"), folded.count("<li>")), (6, 2))
        self.assertIn("ещё 2", folded)
        self.assertEqual((empty, scenarios_only), ("", ""))


    @unittest.skipUnless(shutil.which("node"), "нужен node")
    def test_decision_card_names_the_task_question_or_item_it_came_from(self):
        template = (Path(page.__file__).parent / "templates" / "page_template.html").read_text()
        start = template.index("const idLink")
        source = template[start:template.index("function decidedView", start)]
        script = f"""const esc = s => String(s ?? ''), refTitle = () => '', DATA = {{ task: true }};
{source}
const fork = from => ({{ kind: "decision", decision: {{ from }} }});
console.log(JSON.stringify([decisionFromHtml(fork("task:7")), decisionFromHtml(fork("S-1-3")), decisionFromHtml(fork(undefined)), decisionFromHtml({{ kind: "claim", claim: {{}} }})]));"""

        task, item, none, claim = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)

        self.assertEqual(task, '<p class="c-desc">Возникла из <button type="button" class="linkish" data-phase="taskq">вопроса 7</button></p>')
        self.assertEqual(item, '<p class="c-desc">Возникла из замечания к <button type="button" class="linkish mono" data-ref="S-1-3">S-1-3</button></p>')
        self.assertEqual((none, claim), ("", ""))

    @unittest.skipUnless(shutil.which("node"), "нужен node")
    def test_requires_line_names_option_and_the_other_option_signed_by_owner(self):
        template = (Path(page.__file__).parent / "templates" / "page_template.html").read_text()
        helpers = template[template.index("const optionTitle"):template.index("\n", template.index("const idLink"))]
        options = template[template.index("const chosenOption"):template.index("const pendingRewrites")]
        start = template.index("function requiresLine")
        source = template[start:template.index("\n}\n", start) + 3]
        script = f"""const esc = s => String(s ?? ''), verdicts = {{}}, rechoosing = () => false;
const entryById = {{ "D-1": {{ kind: "decision", readonly: true, decision: {{ decision: "Обход кассы?", chosen_text: "a: запретить",
  options: [{{ id: "a", title: "запретить" }}, {{ id: "b", title: "разрешить" }}] }} }} }};
{options}
{helpers}
{source}
console.log(JSON.stringify(requiresLine({{ decision: "D-1", option: "b" }})));"""

        html = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)

        self.assertEqual(html, '<span class="lbl">Только при выборе</span> <button type="button" class="linkish mono" data-ref="D-1" '
                               'title="Обход кассы? · выбрано: a «запретить»">D-1</button> = b «разрешить» · выбран другой: a «запретить»')


class EvidenceTests(TaskFixture):

    def mutations(self, other="killed"):
        results = self.root / "results" / "run-1"
        results.mkdir(parents=True, exist_ok=True)
        rounds.write_json(results / "mutations.json", {"head": "x", "items": [
            {"id": "m1", "file": "ok_admin/app/Refund.scala", "old": "Ok", "new": "Forbidden", "status": "killed"},
            {"id": "m2", "file": "ok_admin/app/Other.scala", "old": "a", "new": "b", "status": other}]})
        return str(self.root / "results")

    def test_red_run_and_killed_mutations_from_results_make_enough_evidence(self):
        items = self.build_task("--mutations", self.mutations())

        self.assertEqual(items["pin:S-1-1"]["evidence_of"], {"red": True, "mutation": "killed", "found": True, "enough": True})
        self.assertEqual(items["pin:S-1-2"]["evidence_of"], {"red": True, "mutation": "none", "found": True, "enough": True})
        self.assertEqual(self.build_task("--mutations", self.mutations("survived"))["pin:S-1-1"]["evidence_of"],
                         {"red": True, "mutation": "survived", "found": True, "enough": False})
        self.write_journal([JOURNAL[0], {**JOURNAL[1], "tests": [{**JOURNAL[1]["tests"][0], "name": "S-1-1 нет такого"}]}])
        self.assertEqual(self.build_task("--mutations", self.mutations())["pin:S-1-1"]["evidence_of"]["enough"], False)

    def test_mutation_described_in_journal_but_not_run_is_pending_and_named_in_output(self):
        items = self.build_task()

        self.assertEqual(items["pin:S-1-1"]["evidence_of"], {"red": True, "mutation": "pending", "found": True, "enough": False})
        self.assertEqual(items["pin:S-1-2"]["evidence_of"]["mutation"], "none")
        self.assertIn("Мутации не прогонялись (high): S-1-1 — sayso mutations-plan, sayso mutations, пересборка с --mutations", self.output)

    def test_pin_mutation_carries_status_class_and_why_from_results(self):
        results = self.mutations("survived")
        data = json.loads((Path(results) / "run-1/mutations.json").read_text())
        data["items"][1].update({"class": "diagnostic", "why": "исход только в логе"})
        rounds.write_json(Path(results) / "run-1/mutations.json", data)

        mutations = {m["file"]: m for m in self.build_task("--mutations", results)["pin:S-1-1"]["pin"]["mutations"]}

        self.assertEqual(mutations["ok_admin/app/Refund.scala"]["status"], "killed")
        other = mutations["ok_admin/app/Other.scala"]
        self.assertEqual((other["status"], other["class"], other["why"]), ("survived", "diagnostic", "исход только в логе"))

    def test_evidence_verdict_is_signed_with_chosen_via_evidence(self):
        self.sign(self.closed_forks())
        self.build_task("--mutations", self.mutations())
        rounds.write_json(self.pack / "verdicts.json", {"pin:S-1-1": {"v": "ok", "choice": "evidence"}, "pin:S-1-2": {"v": "ok", "choice": "ok"}})

        with contextlib.redirect_stdout(io.StringIO()) as out:
            approvals.main(["--pack", str(self.pack), "--draft", str(self.spec), "--by", "kirill"])

        pinned = yaml.safe_load((self.spec / "pins.yaml").read_text())
        self.assertEqual({(entry["scenario"], entry.get("chosen_via")) for entry in pinned}, {("S-1-1", "evidence"), ("S-1-2", None)})
        self.assertIn("Сценариев с подписью тестов: по доказательствам 1, глазами 1", out.getvalue())

    @unittest.skipUnless(shutil.which("node"), "нужен node")
    def test_accept_by_evidence_signs_only_queued_tests_with_enough_evidence(self):
        template = (Path(page.__file__).parent / "templates" / "page_template.html").read_text()
        source = template[template.index("const byEvidence"):template.index("function taskFilters")]
        status = template[template.index("function rowStatus"):template.index("function listHtml")]
        state = (Path(page.__file__).parent / "templates" / "page_state.js").read_text()
        script = f"""{state}
const esc = s => String(s ?? ''), verdicts = {{}}, saveVerdicts = () => {{}}, refreshQueue = () => {{}};
const entryById = {{}}, stateOf = e => itemState(e, verdicts[e.id], []);
const sourceOf = e => e.claim || {{}}, pinMode = e => e.id.startsWith("pin:"), inQueue = e => !!e.claim.queue, reviewed = id => !!verdicts[id];
const unreadAnswer = () => false, waitingRound = () => null, dayMonth = d => d, groupMembers = () => [], fixedBlock = null;
const pin = (id, proof, queue = true) => ({{ id, claim: {{ queue, evidence_of: proof, pin_reason: {{ kind: "first" }}, pin: {{ reds: [{{ how: "assert" }}] }} }} }});
const entries = [pin("pin:S-1", {{ red: true, mutation: "killed", enough: true }}), pin("pin:S-2", {{ red: true, mutation: "none", enough: false }}),
  pin("pin:S-3", {{ red: false, mutation: "none", enough: false }}), pin("pin:S-4", {{ red: true, mutation: "killed", enough: true }}, false)];
{source}
{status}
const line = evidenceHtml(entries[0]), statuses = entries.map(e => rowStatus(e).text);
acceptByEvidence();
console.log(JSON.stringify([line, statuses, verdicts]));"""

        line, statuses, verdicts = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)

        self.assertIn("красный прогон: assert · мутация: поймана · достаточно для подписи", line)
        self.assertEqual(statuses[:3], ["первый раз", "нет мутации", "нет красного прогона"])
        self.assertEqual(list(verdicts), ["pin:S-1"])
        self.assertEqual(verdicts["pin:S-1"]["choice"], "evidence")


class JudgeTests(TaskFixture):

    def setUp(self):
        super().setUp()
        self.write_journal([JOURNAL[0], {key: value for key, value in JOURNAL[1].items() if key != "mutation"}])
        self.path = self.root / "local" / "judge.yaml"

    def judge(self, verdict, body_hash=None):
        test = self.build_task()["pin:S-1-1"]["pin"]["tests"][0]
        self.path.write_text(yaml.safe_dump([{"scenario": "S-1-1", "test": pin_pack.test_key(test), "body_hash": body_hash or test["body_hash"],
                                              "verdict": verdict, "why": "ассерт status mustBe 200 ловит любой другой ответ"}], allow_unicode=True))
        return self.build_task("--judge", str(self.path))["pin:S-1-1"]["evidence_of"]

    def test_judge_protects_makes_high_test_without_mutation_enough(self):
        self.assertEqual(self.judge("protects"), {"red": True, "mutation": "none", "found": True, "enough": True, "judge": "protects",
                                                  "judge_why": "ассерт status mustBe 200 ловит любой другой ответ"})
        self.assertIn("по доказательствам 1 (из них по судье 1)", self.output)

    def test_high_test_without_mutation_and_verdict_is_listed_for_the_judge(self):
        self.build_task()

        self.assertIn("Для судьи (high без мутации и без вердикта): S-1-1", self.output)

    def test_high_test_without_mutation_in_journal_has_none_and_is_not_named_as_not_run(self):
        evidence = self.build_task()["pin:S-1-1"]["evidence_of"]

        self.assertEqual(evidence["mutation"], "none")
        self.assertNotIn("Мутации не прогонялись", self.output)

    def test_judge_does_not_protect_leaves_high_test_without_mutation_short_of_evidence(self):
        evidence = self.judge("does_not_protect")

        self.assertEqual((evidence["enough"], evidence["judge"]), (False, "does_not_protect"))

    def test_judge_verdict_on_another_body_is_stale_and_not_enough(self):
        evidence = self.judge("protects", body_hash="000000000000")

        self.assertEqual((evidence["enough"], evidence["judge"], evidence["judge_why"]), (False, "stale", ""))

    def test_judge_does_not_count_when_test_has_mutation_result(self):
        self.judge("protects")
        self.write_journal(JOURNAL)
        results = self.root / "results" / "mutations.json"
        results.parent.mkdir()
        rounds.write_json(results, {"head": "x", "items": [{"id": "m1", "file": "ok_admin/app/Refund.scala", "old": "Ok", "new": "Forbidden", "status": "survived"}]})

        evidence = self.build_task("--judge", str(self.path), "--mutations", str(results))["pin:S-1-1"]["evidence_of"]

        self.assertEqual(evidence, {"red": True, "mutation": "survived", "found": True, "enough": False})

    def test_judge_does_not_replace_mutation_not_run_yet(self):
        self.judge("protects")
        self.write_journal(JOURNAL)

        evidence = self.build_task("--judge", str(self.path))["pin:S-1-1"]["evidence_of"]

        self.assertEqual(evidence, {"red": True, "mutation": "pending", "found": True, "enough": False})

    def test_evidence_verdict_by_judge_is_signed_with_judge_mark(self):
        self.sign(self.closed_forks())
        self.judge("protects")
        rounds.write_json(self.pack / "verdicts.json", {"pin:S-1-1": {"v": "ok", "choice": "evidence"}, "pin:S-1-2": {"v": "ok", "choice": "evidence"}})

        with contextlib.redirect_stdout(io.StringIO()) as out:
            approvals.main(["--pack", str(self.pack), "--draft", str(self.spec), "--by", "kirill"])

        pinned = {entry["scenario"]: entry for entry in yaml.safe_load((self.spec / "pins.yaml").read_text())}
        self.assertEqual((pinned["S-1-1"]["chosen_via"], pinned["S-1-1"].get("judge")), ("evidence", True))
        self.assertNotIn("judge", pinned["S-1-2"])
        self.assertIn("по доказательствам 2 (из них по судье 1)", out.getvalue())

    def test_rebuild_repeats_judge_flag(self):
        self.judge("protects")
        self.assertEqual(yaml.safe_load((self.pack / "pack.yaml").read_text())["judge"], str(self.path.resolve()))

        with contextlib.redirect_stdout(io.StringIO()):
            rebuild.main([str(self.pack)])

        claims = {item["id"]: item for item in json.loads((self.pack / "claims.json").read_text())["items"]}
        self.assertEqual(claims["pin:S-1-1"]["evidence_of"]["judge"], "protects")

    @unittest.skipUnless(shutil.which("node"), "нужен node")
    def test_card_shows_judge_verdict_with_why_and_list_says_why_evidence_is_short(self):
        template = (Path(page.__file__).parent / "templates" / "page_template.html").read_text()
        source = template[template.index("const byEvidence"):template.index("function taskFilters")]
        status = template[template.index("function rowStatus"):template.index("function listHtml")]
        state = (Path(page.__file__).parent / "templates" / "page_state.js").read_text()
        script = f"""{state}
const esc = s => String(s ?? ''), verdicts = {{}}, saveVerdicts = () => {{}}, refreshQueue = () => {{}};
const entryById = {{}}, stateOf = e => itemState(e, verdicts[e.id], []);
const sourceOf = e => e.claim || {{}}, pinMode = e => e.id.startsWith("pin:"), inQueue = e => !!e.claim.queue, reviewed = id => !!verdicts[id];
const unreadAnswer = () => false, waitingRound = () => null, dayMonth = d => d, groupMembers = () => [], fixedBlock = null;
const pin = (id, proof) => ({{ id, claim: {{ queue: true, evidence_of: proof, pin_reason: {{ kind: "first" }}, pin: {{ reds: [{{ how: "assert" }}] }} }} }});
const entries = [pin("pin:S-1", {{ red: true, mutation: "none", enough: true, judge: "protects", judge_why: "ассерт ловит" }}),
  pin("pin:S-2", {{ red: true, mutation: "none", enough: false, judge: "does_not_protect", judge_why: "нет ассерта на текст" }}),
  pin("pin:S-3", {{ red: true, mutation: "none", enough: false, judge: "stale", judge_why: "" }})];
{source}
{status}
console.log(JSON.stringify([entries.map(evidenceHtml), entries.map(e => rowStatus(e).text)]));"""

        lines, statuses = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)

        self.assertIn("мутация: в журнале нет · судья: защищает — ассерт ловит · достаточно для подписи", lines[0])
        self.assertIn("судья: не защищает — нет ассерта на текст", lines[1])
        self.assertTrue(lines[2].endswith("судья: устарел</p>"))
        self.assertEqual(statuses, ["первый раз", "судья: не защищает", "судья: устарел"])


class SendButtonTests(unittest.TestCase):

    @unittest.skipUnless(shutil.which("node"), "нужен node")
    def test_send_button_counts_every_unsent_verdict_and_drops_to_nothing_after_sending(self):
        template = (Path(page.__file__).parent / "templates" / "page_template.html").read_text()
        start = template.index("const draftItems")
        source = template[start:template.index("\n}\n", template.index("function batchHtml")) + 3]
        state = (Path(page.__file__).parent / "templates" / "page_state.js").read_text()
        script = f"""{state}
const entries = [{{ id: "S-1" }}, {{ id: "pin:S-2" }}, {{ id: "D-3" }}, {{ id: "S-4", readonly: true }}, {{ id: "S-5" }}];
const verdicts = {{ "S-1": {{ v: "ok", choice: "ok" }}, "pin:S-2": {{ v: "ok", choice: "evidence" }}, "D-3": {{ v: "bad", choice: "opt1", note: "не так" }},
  "S-4": {{ v: "ok", choice: "ok" }}, "S-5": {{ v: "ok", choice: "group", sent: 2 }} }};
const server = {{ rounds: [] }}, answerOf = () => null, replyOf = () => null, waitingRound = () => null, productDrafts = () => [], pushVerdicts = () => {{}};
const vOf = id => verdicts[id]?.v, stateOf = e => itemState(e, verdicts[e.id], server.rounds);
{source}
const before = [unsentCount(), draftItems().map(e => e.id), confirmedItems().map(e => e.id), batchHtml()];
[...draftItems(), ...confirmedItems()].forEach(e => {{ verdicts[e.id].sent = 3; }});
console.log(JSON.stringify([...before, unsentCount(), batchHtml()]));"""

        count, drafts, confirmed, button, after, empty = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)

        self.assertEqual((count, drafts, confirmed), (3, ["D-3"], ["S-1", "pin:S-2"]))
        self.assertIn('Отправить агенту · <span class="cnt">3</span>', button)
        self.assertEqual((after, empty), (0, '<span class="c-wait">Нечего отправлять</span>'))


class SecondRepoTests(TaskFixture):

    BACKEND_SPEC = """package ru.gw

class OkAdminSpec extends BaseSpec {
  "S-1-1 вызывать ok-admin с токеном" in {
    val response = client.refund()
    response.status mustBe 204
  }
}
"""

    def setUp(self):
        super().setUp()
        self.backend = self.root / "backend-wt"
        (self.backend / "gateway" / "test").mkdir(parents=True)
        (self.backend / "gateway" / "test" / "OkAdminSpec.scala").write_text(self.BACKEND_SPEC)
        subprocess.run(["git", "init", "-q"], cwd=self.backend, check=True)
        subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "add", "-A"], cwd=self.backend, check=True)
        subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base"], cwd=self.backend, check=True)
        backend_record = {"scenario": "S-1-1", "tests": [{"module": "backend/gateway-web-main", "suite": "ru.gw.OkAdminSpec", "name": "S-1-1 вызывать ok-admin с токеном"}],
                          "red": {"how": "compile", "tail": "not found"}, "mutation": {"file": "gateway/Client.scala", "old": "a", "new": "b", "verified": True}}
        docs_record = {"scenario": "S-1-2", "tests": [], "red": {"how": "docs", "tail": "порядок выкатки"}, "note": "docs/rollout.md, раздел «Откат»"}
        self.write_journal([backend_record, docs_record])

    def test_backend_test_is_read_from_its_worktree_and_verified_mutation_counts_as_killed(self):
        self.sign(self.closed_forks())
        items = self.build_task("--repo-extra", f"backend={self.backend}")
        test = items["pin:S-1-1"]["pin"]["tests"][0]

        self.assertEqual((test["found"], test["repo"], test["file"], test["line"]), (True, "backend", "gateway/test/OkAdminSpec.scala", 4))
        self.assertEqual(items["pin:S-1-1"]["code"], [])
        self.assertEqual(items["pin:S-1-1"]["evidence_of"], {"red": True, "mutation": "killed", "found": True, "enough": True})
        self.assertFalse(self.build_task()["pin:S-1-1"]["pin"]["tests"][0]["found"])

    def test_documented_only_scenario_is_out_of_the_test_queue(self):
        item = self.build_task("--repo-extra", f"backend={self.backend}")["pin:S-1-2"]

        self.assertEqual((item["queue"], item["readonly"], item["docs"], item["section"]), (False, True, True, "signed"))
        self.assertEqual(item["signed"], "проверяется документом: docs/rollout.md, раздел «Откат»")
        self.assertEqual(item["evidence"], {"level": "none", "refs": []})

    def test_approve_writes_repo_into_pins_of_backend_tests(self):
        self.sign(self.closed_forks())
        items = self.build_task("--repo-extra", f"backend={self.backend}")
        rounds.write_json(self.pack / "verdicts.json", {"pin:S-1-1": {"v": "ok", "choice": "evidence", "hash": approvals.verdict_hash(items["pin:S-1-1"])}})

        with contextlib.redirect_stdout(io.StringIO()):
            approvals.main(["--pack", str(self.pack), "--draft", str(self.spec), "--by", "kirill"])

        pinned = yaml.safe_load((self.spec / "pins.yaml").read_text())
        self.assertEqual([(entry["scenario"], entry["repo"], entry["chosen_via"]) for entry in pinned], [("S-1-1", "backend", "evidence")])


    def backend_git(self, *args):
        return subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=self.backend, capture_output=True, text=True, check=True).stdout

    def neighbour_report(self, extra):
        self.build_task("--repo-extra", extra)
        claims = json.loads((self.pack / "claims.json").read_text())
        next(claim for claim in claims["items"] if claim["id"] == "S-1-1")["code"] = [
            "backend:gateway/Old.scala:1", "backend:gateway/Missing.scala", "nginx:conf/a.conf:1-3", "nginx:conf/b.conf"]
        rounds.write_json(self.pack / "claims.json", claims)
        return validate.validate(self.root, self.pack, "HEAD", self.head)

    def test_neighbour_refs_are_checked_at_its_head_or_pinned_base_and_only_warn(self):
        (self.backend / "gateway" / "Old.scala").write_text("object Old\n")
        self.backend_git("add", "-A")
        self.backend_git("commit", "-qm", "base")
        base = self.backend_git("rev-parse", "HEAD").strip()
        self.backend_git("rm", "-q", "gateway/Old.scala")
        self.backend_git("commit", "-qm", "remove")
        head = self.backend_git("rev-parse", "HEAD").strip()

        at_head = self.neighbour_report(f"backend={self.backend}")
        at_base = self.neighbour_report(f"backend={self.backend}@{base[:9]}")

        self.assertEqual((at_head.errors, at_base.errors), ([], []))
        self.assertIn(f"claims.json:S-1-1: нет в соседнем репозитории backend на {head[:9]}: ссылок 2, первая backend:gateway/Old.scala:1", at_head.warnings)
        self.assertIn(f"claims.json:S-1-1: нет в соседнем репозитории backend на {base[:9]}: ссылок 1, первая backend:gateway/Missing.scala", at_base.warnings)
        self.assertIn("claims.json:S-1-1: ссылка на чужой репозиторий без worktree: nginx (ссылок 2); "
                      "передай его в task-pack через --repo-extra nginx=<путь>[@sha]", at_base.warnings)
        pinned = f"{self.backend.resolve()}@{base[:9]}"
        self.assertEqual(self.task_meta()["repo_extra"], {"backend": pinned})
        self.assertEqual(yaml.safe_load((self.pack / "pack.yaml").read_text())["repo_extra"], f"backend={pinned}")
        self.assertTrue(self.build_task("--repo-extra", f"backend={self.backend}@{base[:9]}")["pin:S-1-1"]["pin"]["tests"][0]["found"])


class ResignDiffTests(TaskFixture):

    def scenario(self, scenario_id):
        return next(item for item in approvals.load_draft(self.spec)["scenario"] if item["id"] == scenario_id)

    def resign_after(self, old, new, message="edit S-1-1"):
        signed_hash = approvals.item_hash("scenario", self.scenario("S-1-1"))
        self.sign([self.signature("S-1-1", verdict="approved")])
        scenarios = self.spec / "scenarios.yaml"
        scenarios.write_text(scenarios.read_text().replace(old, new))
        self.git("commit", "-qam", message)
        return signed_hash

    def amend(self):
        self.write("spec/changes/KO-1/change.yaml", "task: KO-1\ngoal: Админ возвращает продажу\nrepos: [online]\nnon_goals: [Письма]\n"
                   "amendments: [{id: AM-1-1, at: 2026-11-08, what: письма делаем, removes_non_goals: [0], round: 3},\n"
                   "  {id: AM-1-2, at: 2026-11-08, what: и отчёты, removes_non_goals: [0], round: 4}]\n")
        self.git("commit", "-qam", "Record AM-1-1")

    def test_signed_version_is_found_in_history_with_commits_that_changed_it(self):
        signed_hash = self.resign_after("then: ответ 200", "then: ответ 200 и письмо", "Add the letter to S-1-1")
        self.git("commit", "-q", "--allow-empty", "-m", "unrelated")

        versions = task_pack.signed_versions(self.root, self.spec, {"S-1-1": ("scenario", signed_hash), "S-1-2": ("scenario", "000000000000")})

        self.assertEqual(list(versions), ["S-1-1"])
        self.assertEqual((versions["S-1-1"]["item"]["then"], versions["S-1-1"]["changes"]), ("ответ 200", ["Add the letter to S-1-1"]))

    def test_resign_item_is_marked_by_amendment_named_in_commit_that_changed_it(self):
        self.amend()
        self.resign_after("then: ответ 200", "then: ответ 200 и письмо", "Rewrite S-1-1 after AM-9-9 and AM-1-1")

        item = self.build_task()["S-1-1"]

        self.assertEqual((item["after_amendment"], item["signed_edit"]["fields"][3]["ops"]), ("AM-1-1", [["=", "ответ 200"], ["+", "и письмо"]]))

    def test_amendments_field_of_scenario_wins_over_commit_subject(self):
        self.amend()
        self.resign_after("then: ответ 200\n", "then: ответ 200 и письмо\n  amendments: [AM-1-2]\n", "Rewrite S-1-1 after AM-1-1")

        self.assertEqual(self.build_task()["S-1-1"]["after_amendment"], "AM-1-2")

    def test_changed_summary_gets_its_own_diff_beside_signed_fields(self):
        scenarios = self.spec / "scenarios.yaml"
        scenarios.write_text(scenarios.read_text().replace("  then: ответ 200\n", "  then: ответ 200\n  summary: Админ возвращает\n"))
        self.git("commit", "-qam", "summary")
        self.resign_after("then: ответ 200\n  summary: Админ возвращает", "then: ответ 200 OK\n  summary: Админ возвращает деньги")

        edit = self.build_task()["S-1-1"]["signed_edit"]

        self.assertEqual(edit["summary"], {"signed": "Админ возвращает", "ops": [["=", "Админ возвращает"], ["+", "деньги"]]})
        self.assertNotIn("after_amendment", self.build_task()["S-1-1"])

    def test_small_edit_has_word_diff_and_big_rewrite_of_then_does_not(self):
        signed = {"title": "Возврат", "given": "продажа оплачена картой в кассе кинотеатра", "when": "админ вызывает возврат", "then": "ответ 200 продажа refunded"}
        small = {**signed, "when": "пользователь Kinoplan вызывает возврат"}
        rewritten = {**signed, "then": "ответ 409 жёлтое подтверждение"}

        edit = draft_pack.edit_summary("scenario", signed, small)

        self.assertTrue(edit["small"])
        self.assertEqual([field["ops"] for field in edit["fields"]],
                         [None, None, [["-", "админ"], ["+", "пользователь Kinoplan"], ["=", "вызывает возврат"]], None])
        self.assertFalse(draft_pack.edit_summary("scenario", signed, rewritten)["small"])
        self.assertFalse(draft_pack.edit_summary("scenario", signed, {key: f"{value} совсем другой текст тут" for key, value in signed.items()})["small"])

    def test_long_unchanged_run_is_folded_to_five_words_around_the_edit(self):
        words = " ".join(f"w{n}" for n in range(20))

        self.assertEqual(draft_pack.word_ops(f"{words} старое {words}", f"{words} новое {words}"),
                         [["=", "… w15 w16 w17 w18 w19"], ["-", "старое"], ["+", "новое"], ["=", "w0 w1 w2 w3 w4 …"]])

    def test_task_pack_gives_resign_item_its_signed_edit(self):
        self.resign_after("then: ответ 200", "then: ответ 200 OK")

        item = self.build_task()["S-1-1"]

        self.assertEqual((item["section"], item["signed_edit"]["small"]), ("resign", True))
        self.assertEqual(item["signed_edit"]["fields"][3]["ops"], [["=", "ответ 200"], ["+", "OK"]])

    def test_task_pack_gives_changed_scenario_the_text_it_replaces(self):
        self.write("spec/orders/scenarios.yaml", yaml.safe_dump([{"id": "S-0-1", "title": "Админ возвращает продажу", "given": "продажа оплачена",
                                                                 "when": "админ вызывает возврат", "then": "ответ 204"}], allow_unicode=True))
        scenarios = (self.spec / "scenarios.yaml").read_text().replace("  kind: new\n", "  kind: changed\n  replaces: S-0-1\n", 1)
        (self.spec / "scenarios.yaml").write_text(scenarios)

        replaced = self.build_task()["S-1-1"]["replaced"]

        self.assertEqual((replaced["id"], replaced["then"], replaced["fields"][3]["ops"]), ("S-0-1", "ответ 204", [["=", "ответ"], ["-", "204"], ["+", "200"]]))

    @unittest.skipUnless(shutil.which("node"), "нужен node")
    def test_small_edit_card_shows_word_diff_and_confirm_edit_button(self):
        template = (Path(page.__file__).parent / "templates" / "page_template.html").read_text()
        start = template.index("const opsHtml")
        source = template[start:template.index("function signedTextHtml", start)]
        choices = template[template.index("const verdictChoices"):template.index("];", template.index("const verdictChoices")) + 2]
        script = f"""const esc = s => String(s ?? ''), sourceOf = e => e.claim || {{}}, pinMode = () => false;
const {{ checkableAssumption }} = require({json.dumps(str(Path(page.__file__).parent / "templates" / "page_state.js"))});
const smallEdit = e => !!sourceOf(e).signed_edit?.small;
{source}
{choices}
const e = {{ claim: {{ signed_edit: {{ small: true, fields: [{{ label: "Дано", ops: null }}, {{ label: "Когда", ops: [["-", "админ"], ["+", "Kinoplan"], ["=", "вызывает"]] }}] }} }} }};
console.log(JSON.stringify([editHtml(e), verdictChoices(e)[0].title]));"""

        html, first = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)

        self.assertIn('<del>админ</del> <ins>Kinoplan</ins> <span class="d-same">вызывает</span>', html)
        self.assertIn('<span class="d-none">без изменений</span>', html)
        self.assertEqual(first, "Подтверждаю правку")


    @unittest.skipUnless(shutil.which("node"), "нужен node")
    def test_resign_card_names_amendment_with_lifted_non_goal_and_diffs_summary(self):
        template = (Path(page.__file__).parent / "templates" / "page_template.html").read_text()
        start = template.index("const opsHtml")
        source = template[start:template.index("function signedTextHtml", start)]
        script = f"""const esc = s => String(s ?? ''), sourceOf = e => e.claim || {{}}, dayMonth = d => d.slice(8, 10) + '.' + d.slice(5, 7);
const SCOPE = {{ amendments: [{{ id: "AM-1-1", what: "письма делаем", removes_non_goals: [4] }}] }};
{source}
const e = {{ claim: {{ resign_at: "2026-11-08T01:50", after_amendment: "AM-1-1",
  signed_edit: {{ small: false, summary: {{ ops: [["=", "Админ"], ["+", "деньги"]] }}, fields: [{{ label: "Тогда", ops: null }}] }} }} }};
console.log(JSON.stringify(editHtml(e)));"""

        html = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)

        self.assertIn('Текст переписан после поправки <button type="button" class="linkish mono" data-phase="scope">AM-1-1</button>'
                      ' (снятие пункта 4 из рамок: письма делаем)', html)
        self.assertIn('<b>Что изменилось с подписи 08.11</b>', html)
        self.assertIn('<span class="gwt-lbl">Кратко</span><span><span class="d-same">Админ</span> <ins>деньги</ins></span>', html)

class CauseExcerptTests(TaskFixture):

    SOURCE = "class A {\n  notify()\n  def notify(): Unit = ()\n}\n"

    def refs(self, cause):
        return page.cause_refs(cause, lambda path: self.SOURCE if path == "app/A.scala" else None)

    def test_line_after_path_wins_then_definition_of_identifier_then_its_first_use(self):
        self.assertEqual(self.refs("app/A.scala:4 что-то; app/A.scala notify — письмо"), ["app/A.scala:4", "app/A.scala:3"])
        self.assertEqual(page.cause_refs("app/A.scala notify", lambda path: "class A {\n  notify()\n}"), ["app/A.scala:2"])

    def test_cause_without_path_or_with_missing_file_gives_no_refs(self):
        self.assertEqual(self.refs("расхождение черновиков A/B; Refund.scala:142; app/Gone.scala:3; docs/x.md"), [])

    def test_decision_page_shows_excerpt_from_cause_when_it_has_no_code(self):
        self.write("spec/changes/KO-1/decisions.yaml", yaml.safe_dump([{**DECISIONS[0], "cause": f"{SPEC_FILE} call — без права"}, DECISIONS[1]], allow_unicode=True))
        self.build_task()
        out = self.pack / "page.html"

        subprocess.run([sys.executable, "-m", "sayso.page", "--inputs", str(self.pack), "--head", self.head, "--title", "KO-1",
                        "--out", str(out)], cwd=self.root, capture_output=True, text=True, check=True)

        data = json.loads((out.parent / "data.json").read_text())
        decisions = {decision["id"]: decision for decision in data["decisions"]}
        self.assertEqual([excerpt["ref"] for excerpt in decisions["D-1-1"]["excerpts"]], [f"{SPEC_FILE}:7"])
        self.assertEqual(decisions["D-1-2"]["excerpts"], [])


class TaskApproveTests(TaskFixture):

    def setUp(self):
        super().setUp()
        self.old = self.signature("S-1-2", verdict="approved")
        self.sign([self.old])
        self.other_pin = {"scenario": "S-1-2", "test": pin_pack.test_key(JOURNAL[0]["tests"][0]), "body_hash": "aaaaaaaaaaaa",
                          "by": "anna", "at": "2026-11-01T10:00", "verdict": "approved"}
        self.removed_pin = {**self.other_pin, "scenario": "S-1-9", "test": {"module": "m", "suite": "s", "name": "n"}}
        (self.spec / "pins.yaml").write_text(yaml.safe_dump([self.other_pin, self.removed_pin], allow_unicode=True))
        self.items = self.build_task()

    def test_approve_writes_spec_verdicts_to_approvals_and_pin_verdicts_to_pins_keeping_others_even_while_tests_locked(self):
        signed, pinned, output = self.approve_task({"D-1-1": {"v": "bad", "choice": "opt1"}, "pin:S-1-1": {"v": "ok", "choice": "ok"}})

        self.assertEqual([(entry["id"], entry.get("chosen", entry.get("verdict"))) for entry in signed], [("S-1-2", "approved"), ("D-1-1", "b")])
        self.assertEqual(signed[0], self.old)
        self.assertEqual([(entry["scenario"], entry["test"]["name"]) for entry in pinned],
                         [("S-1-2", "S-1-2 возврат без права отклонён"), ("S-1-1", "S-1-1 админ возвращает продажу"), ("S-1-1", "S-1-2 возврат без права отклонён")])
        self.assertIn("Удалены подписи несуществующих тестов (1): S-1-9 s n", output)
        self.assertIn("Выбрано не реализованное (1): D-1-1 (реализовано a, выбрано b)", output)

    def test_approve_marks_pin_of_changed_body_stale_and_fills_scenario_tests_without_changing_hashes(self):
        before = {item["id"]: approvals.item_hash("scenario", item) for item in approvals.load_draft(self.spec)["scenario"]}

        _, pinned, output = self.approve_task({"pin:S-1-1": {"v": "ok", "choice": "ok"}})
        self.approve_task({"pin:S-1-1": {"v": "ok", "choice": "ok"}})

        self.assertEqual([(entry["scenario"], entry.get("stale")) for entry in pinned], [("S-1-2", True), ("S-1-1", None), ("S-1-1", None)])
        self.assertIn("Подписи тестов устарели, тело изменилось (1): S-1-2 S-1-2 возврат без права отклонён", output)
        text = (self.spec / "scenarios.yaml").read_text()
        scenarios = {item["id"]: item for item in yaml.safe_load(text)}
        self.assertEqual(scenarios["S-1-1"]["tests"], [
            {"repo": "online", "module": "ok-admin", "suite": "controllers.RefundSpec", "name": "S-1-1 админ возвращает продажу"},
            {"repo": "online", "module": "ok-admin", "suite": "controllers.RefundSpec", "name": "S-1-2 возврат без права отклонён"}])
        self.assertNotIn("tests", scenarios["S-1-2"])
        self.assertTrue(text.startswith("# Возврат из админки\n"))
        self.assertEqual({item_id: approvals.item_hash("scenario", item) for item_id, item in scenarios.items()}, before)

    def test_filled_tests_keep_existing_entries_and_replace_inline_empty_list(self):
        path = self.spec / "scenarios.yaml"
        path.write_text(path.read_text().replace("  source: jira\n", "  source: jira\n  tests: []\n", 1)
                        .replace("  negative_of: S-1-1\n", "  negative_of: S-1-1\n  tests:\n    - {repo: online, name: старый тест}\n"))
        test = {"module": "m", "suite": "s", "name": "n"}

        filled = pins.fill_tests(path, {"S-1-1": [test], "S-1-2": [test, {"name": "старый тест", "suite": None}]})

        self.assertEqual(filled, ["S-1-1", "S-1-2"])
        scenarios = {item["id"]: item for item in yaml.safe_load(path.read_text())}
        self.assertEqual((scenarios["S-1-1"]["tests"], scenarios["S-1-2"]["tests"]), ([test], [{"repo": "online", "name": "старый тест"}, test]))
        self.assertNotIn("  tests: \n", path.read_text())
        self.assertEqual(pins.fill_tests(path, {"S-1-1": [test]}), [])

    def test_verdict_on_read_only_item_is_neither_resigned_nor_reported(self):
        signed, _, output = self.approve_task({"S-1-2": {"v": "bad", "choice": "bad", "note": "не так"}})

        self.assertEqual(signed, [self.old])
        self.assertNotIn("Пропущено", output)


class BranchTests(TaskFixture):

    SCENARIOS = """- id: S-1-3
  title: Возврат вторым способом
  given: выбран способ b
  when: админ вызывает возврат
  then: ответ 202
  kind: new
  risk: medium
  source: jira
  requires: {decision: D-1-1, option: b}
- id: S-1-4
  title: Возврат первым способом
  given: выбран способ a
  when: админ вызывает возврат
  then: ответ 200
  kind: new
  risk: medium
  source: jira
  exclusive_with: [S-1-3]
- id: S-1-5
  title: Права проверяются до поиска
  given: продажи нет
  when: гость вызывает возврат
  then: ответ 403
  kind: new
  risk: low
  source: jira
  rule: D-1-3
"""
    RULE = {"id": "D-1-3", "kind": "rule", "title": "Права раньше существования", "question": "что проверять первым",
            "options": [{"id": "a", "text": "права", "consequence": "403"}, {"id": "b", "text": "существование", "consequence": "404"}],
            "recommendation": "a", "raised": "spec", "scenarios": []}

    def setUp(self):
        super().setUp()
        (self.spec / "scenarios.yaml").write_text((self.spec / "scenarios.yaml").read_text() + self.SCENARIOS)
        (self.spec / "decisions.yaml").write_text(yaml.safe_dump([*DECISIONS, self.RULE], allow_unicode=True))

    def state(self, item):
        return item["queue_state"], item["queue_reason"], item["queue"]

    def test_scenario_waits_for_its_decision_and_drops_when_another_option_is_signed(self):
        self.assertEqual(self.state(self.build_task()["S-1-3"]), ("waits_decision", "ждёт D-1-1", False))

        self.sign(self.closed_forks(chosen="a"))
        self.assertEqual(self.state(self.build_task()["S-1-3"]), ("dropped", "выпал: D-1-1 = a", False))

        self.sign(self.closed_forks(chosen="b"))
        item = self.build_task()["S-1-3"]
        self.assertEqual(self.state(item), ("queued", "", True))
        self.assertEqual(item["requires"], {"decision": "D-1-1", "option": "b"})

    def test_exclusive_pair_is_symmetric_and_approved_partner_drops_the_other(self):
        before = self.build_task()
        self.assertEqual((before["S-1-3"]["exclusive_with"], before["S-1-4"]["exclusive_with"]), (["S-1-4"], ["S-1-3"]))

        self.sign([*self.closed_forks(chosen="b"), self.signature("S-1-4", verdict="approved")])
        items = self.build_task()

        self.assertEqual(self.state(items["S-1-3"]), ("dropped", "выпал: подписан S-1-4", False))
        self.assertEqual(self.state(items["S-1-4"]), ("signed", "", False))
        self.assertNotIn("group", items["S-1-3"])

    def test_rule_lists_its_scenarios_and_goes_first_with_blocking_decision(self):
        items = self.build_task()

        self.assertEqual((items["D-1-3"]["is_rule"], items["D-1-3"]["rule_scenarios"], items["D-1-3"]["blocking"]), (True, ["S-1-5"], False))
        self.assertEqual((items["D-1-1"]["is_rule"], items["D-1-1"]["rule_scenarios"], items["D-1-2"]["blocking"]), (False, [], True))
        self.assertEqual((items["S-1-5"]["rule"], items["S-1-5"]["queue_state"]), ("D-1-3", "queued"))
        self.assertEqual(self.queue(items)[:2], ["D-1-2", "D-1-3"])

    def queue(self, items):
        return [item["id"] for item in sorted((item for item in items.values() if item["queue"]), key=lambda item: item["order"])]

    def test_validator_rejects_unknown_option_and_warns_on_signed_scenario_of_dropped_branch(self):
        self.sign([*self.closed_forks(chosen="a"), self.signature("S-1-3", verdict="approved")])
        self.build_task()
        claims = json.loads((self.pack / "claims.json").read_text())
        for claim in claims["items"]:
            if claim["id"] == "S-1-4":
                claim["requires"] = {"decision": "D-1-1", "option": "z"}
        rounds.write_json(self.pack / "claims.json", claims)

        report = validate.validate(self.root, self.pack, "HEAD", self.head)

        self.assertIn("claims.json:S-1-3: подписан сценарий выпавшей ветви (выпал: D-1-1 = a): подпись была до выбора развилки, "
                      "сценарий вне ветви и не проверяется", report.warnings)
        self.assertNotIn("S-1-3", " ".join(report.errors))
        self.assertIn("claims.json:S-1-4: requires: в D-1-1 нет варианта 'z'", report.errors)

    def validate_with_summary(self, scenario_id, summary, **fields):
        self.build_task()
        claims = json.loads((self.pack / "claims.json").read_text())
        next(claim for claim in claims["items"] if claim["id"] == scenario_id).update(summary=summary, **fields)
        rounds.write_json(self.pack / "claims.json", claims)
        return [warning for warning in validate.validate(self.root, self.pack, "HEAD", self.head).warnings if scenario_id in warning]

    def test_validator_warns_on_variant_of_decision_scenario_does_not_depend_on(self):
        self.sign(self.closed_forks(chosen="b"))

        warnings = self.validate_with_summary("S-1-4", "Если D-1-2 = b, ответ 200")

        self.assertEqual(warnings, ["claims.json:S-1-4: упоминает развилку D-1-2 с вариантом, но не зависит от неё (requires/decisions): "
                                    "объяви зависимость или перепиши словами"])

    def test_validator_warns_on_variant_of_unresolved_decision_from_decisions(self):
        warnings = self.validate_with_summary("S-1-4", "Если выбран вариант a D-1-1, ответ 200", decisions=["D-1-1"])

        self.assertEqual(warnings, ["claims.json:S-1-4: ссылается на вариант нерешённой развилки D-1-1"])

    def test_validator_skips_unresolved_decision_of_own_requires(self):
        self.assertEqual(self.validate_with_summary("S-1-3", "Если выбран вариант b D-1-1, ответ 202"), [])

    def test_validator_accepts_variant_of_declared_signed_decision(self):
        self.sign(self.closed_forks(chosen="b"))

        self.assertEqual(self.validate_with_summary("S-1-3", "При D-1-1 b ответ 202"), [])

    def test_rule_verdict_is_signed_via_rule_and_verdict_on_dropped_scenario_is_skipped(self):
        self.sign(self.closed_forks(chosen="a"))
        self.build_task()

        signed, _, output = self.approve_task({"S-1-5": {"v": "ok", "choice": "ok", "via": "rule"}, "S-1-3": {"v": "ok", "choice": "ok"}})

        self.assertEqual([(entry["id"], entry.get("chosen_via")) for entry in signed if entry["id"].startswith("S-")], [("S-1-5", "rule")])
        self.assertIn("Пропущено: S-1-3: сценарий выпал: D-1-1 = a, оценка не применена", output)


class RebuildTests(TaskFixture):

    def test_task_pack_saves_its_arguments_and_rebuild_repeats_it_with_the_page(self):
        self.build_task("--rework-done", "D-1-1", "--subtitle", "Возврат")
        saved = yaml.safe_load((self.pack / "pack.yaml").read_text())
        self.assertEqual({key: saved[key] for key in ("spec", "journal", "repo", "out", "rework_done", "title", "subtitle", "head")},
                         {"spec": str(self.spec.resolve()), "journal": str(self.journal.resolve()), "repo": str(self.root.resolve()),
                          "out": str(self.pack.resolve()), "rework_done": "D-1-1", "title": "KO-1", "subtitle": "Возврат", "head": self.head})
        self.assertEqual((saved["repo_extra"], saved["mutations"], saved["verify"]), ("", "", ""))
        self.sign(self.closed_forks())

        with contextlib.redirect_stdout(io.StringIO()):
            code = rebuild.main([str(self.pack)])

        decisions = {item["id"]: item for item in json.loads((self.pack / "decisions.json").read_text())["items"]}
        self.assertEqual((code, decisions["D-1-1"].get("readonly")), (0, True))
        self.assertIn("Возврат", (self.pack / "data.json").read_text())

    def test_rebuild_marks_signatures_of_changed_tests_stale_without_signing_new_ones(self):
        self.build_task()
        self.sign(self.closed_forks())
        test = json.loads((self.pack / "claims.json").read_text())
        test = next(item for item in test["items"] if item["id"] == "pin:S-1-2")["pin"]["tests"][0]
        old = {"scenario": "S-1-2", "test": pin_pack.test_key(test), "body_hash": "000000000000", "by": "anna", "at": "2026-11-01T10:00",
               "verdict": "approved"}
        (self.spec / "pins.yaml").write_text(yaml.safe_dump([old], allow_unicode=True, sort_keys=False))

        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = rebuild.main([str(self.pack)])

        self.assertEqual(code, 0)
        self.assertEqual(yaml.safe_load((self.spec / "pins.yaml").read_text()), [{**old, "stale": True}])
        self.assertIn("помечено stale в pins.yaml — 1", out.getvalue())

    def test_rebuild_can_keep_signatures_while_updating_the_coverage_report(self):
        self.build_task()
        self.sign(self.closed_forks())
        claim = next(item for item in json.loads((self.pack / "claims.json").read_text())["items"] if item["id"] == "pin:S-1-2")
        test = pin_pack.test_key(claim["pin"]["tests"][0])
        pinned = self.spec / "pins.yaml"
        pinned.write_text(yaml.safe_dump([{"scenario": "S-1-2", "test": test, "body_hash": "000000000000", "verdict": "approved"}]))
        before = pinned.read_bytes()
        report = self.pack / "test-coverage.json"
        report.unlink()

        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = rebuild.main([str(self.pack), "--keep-pins"])

        self.assertEqual((code, pinned.read_bytes()), (1, before))
        self.assertTrue(report.is_file())
        self.assertIn("подпись не помечена stale", out.getvalue())

    def rebuild_check(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = rebuild.main([str(self.pack)])
        return code, json.loads((self.pack / "draft-check.json").read_text()), out.getvalue()

    def test_rebuild_writes_empty_draft_check_for_clean_draft(self):
        self.build_task()

        code, checked, out = self.rebuild_check()

        self.assertEqual((code, checked["errors"], checked["warnings"]), (0, [], 0))
        self.assertTrue(self.head.startswith(checked["head"]))
        self.assertIn("Черновик: ошибок 0, предупреждений 0", out)

    def test_rebuild_records_draft_errors_without_failing(self):
        self.build_task()
        scenarios = yaml.safe_load((self.spec / "scenarios.yaml").read_text())
        (self.spec / "scenarios.yaml").write_text(yaml.safe_dump([{**item, "source": "review"} if item["id"] == "S-1-1" else item for item in scenarios],
                                                                 allow_unicode=True, sort_keys=False))

        code, checked, out = self.rebuild_check()

        self.assertEqual(code, 0)
        self.assertEqual([entry["where"] for entry in checked["errors"]], ["scenarios.yaml:S-1-1"])
        self.assertIn("источник 'review'", checked["errors"][0]["message"])
        self.assertIn("Черновик: ошибок 1", out)

    def test_rebuild_survives_crashed_draft_check_and_records_it_as_error(self):
        self.build_task()

        with mock.patch.object(validate, "check_draft", side_effect=KeyError("change")):
            code, checked, _ = self.rebuild_check()

        self.assertEqual(code, 0)
        self.assertEqual([entry["message"] for entry in checked["errors"]], ["черновая проверка упала: 'change'"])

    def test_successful_rebuild_removes_watch_failure(self):
        self.build_task()
        (self.pack / rebuild.REBUILD_FAILURE).write_text('{"head": "abc", "error": "упала"}')

        code, _, _ = self.rebuild_check()

        self.assertEqual(code, 0)
        self.assertFalse((self.pack / rebuild.REBUILD_FAILURE).exists())

    def test_rebuild_without_saved_arguments_explains_what_to_do(self):
        self.pack.mkdir()

        with contextlib.redirect_stderr(io.StringIO()) as err:
            code = rebuild.main([str(self.pack)])

        self.assertEqual(code, 1)
        self.assertIn("pack.yaml", err.getvalue())


class RetiredTests(TaskFixture):

    RETIRED = {"by": "D-1-1", "moved_to": ["S-1-1"], "note": "отказ по правам теперь в Тогда S-1-1"}

    def retire(self, retired=RETIRED):
        scenarios = yaml.safe_load((self.spec / "scenarios.yaml").read_text())
        (self.spec / "scenarios.yaml").write_text(yaml.safe_dump([{**item, "retired": retired} if item["id"] == "S-1-2" else item for item in scenarios],
                                                                 allow_unicode=True, sort_keys=False))

    def test_hash_of_items_without_retired_stays_as_before(self):
        scenario = {"id": "S-1-1", "title": "Админ возвращает продажу", "given": "продажа оплачена", "when": "админ вызывает возврат", "then": "ответ 200", "kind": "new"}

        self.assertEqual((approvals.item_hash("scenario", scenario), approvals.item_hash("assumption", {"title": "Касса", "assumption": "касса отвечает"})),
                         ("465306515a29", "c9d6e074cfd5"))

    def test_retired_changes_hash_and_so_do_its_reason_and_targets(self):
        scenario = {"title": "Админ возвращает продажу", "given": "продажа оплачена", "when": "админ вызывает возврат", "then": "ответ 200", "kind": "new"}
        hashes = {approvals.item_hash("scenario", {**scenario, **extra}) for extra in
                  ({}, {"retired": self.RETIRED}, {"retired": {**self.RETIRED, "moved_to": []}}, {"retired": {**self.RETIRED, "by": "AM-1-1"}},
                   {"retired": {**self.RETIRED, "note": "другая заметка"}})}

        self.assertEqual(len(hashes), 4)

    def test_unsigned_retirement_goes_to_the_queue_with_previous_signature_and_signed_edit(self):
        self.sign([*self.closed_forks(), self.signature("S-1-2", verdict="approved")])
        self.retire()

        item = self.build_task()["S-1-2"]

        self.assertEqual((item["section"], item["queue"], item["mode"], item["retired"]), ("retire", True, "draft", self.RETIRED))
        self.assertIn("текст изменился после подписи: было «верно»", item["stale"])
        self.assertEqual([field["ops"] for field in item["signed_edit"]["fields"]], [None, None, None, None])
        self.assertIn("снятия 1", self.output)

    def test_moved_to_as_string_reaches_the_pack_as_a_list_with_the_hash_of_a_list(self):
        self.retire({**self.RETIRED, "moved_to": "S-1-1"})

        item = self.build_task()["S-1-2"]
        scenario = {"title": "Админ возвращает продажу", "given": "продажа оплачена", "when": "админ вызывает возврат", "then": "ответ 200", "kind": "new"}

        self.assertEqual(item["retired"], self.RETIRED)
        self.assertEqual(approvals.item_hash("scenario", {**scenario, "retired": {**self.RETIRED, "moved_to": "S-1-1"}}),
                         approvals.item_hash("scenario", {**scenario, "retired": self.RETIRED}))

    def test_retired_scenario_has_no_test_to_sign(self):
        self.retire()

        self.assertNotIn("pin:S-1-2", self.build_task())

    def test_approve_marks_retirement_signature_and_next_build_keeps_it_out_of_the_queue(self):
        self.sign(self.closed_forks())
        self.retire()
        item = self.build_task()["S-1-2"]

        signed, _, _ = self.approve_task({"S-1-2": {"v": "ok", "choice": "retire", "choiceText": "снятие подтверждено", "hash": item["hash"]}})
        retired = self.build_task()["S-1-2"]

        self.assertEqual({key: value for key, value in next(entry for entry in signed if entry["id"] == "S-1-2").items() if key != "at"},
                         {"id": "S-1-2", "hash": item["hash"], "by": "kirill", "verdict": "approved", "retired": True})
        self.assertEqual((retired["section"], retired["queue"], retired["readonly"]), ("retired", False, True))
        self.assertTrue(retired["signed"].startswith("снятие подтверждено, kirill"))
        self.assertNotIn("S-1-2", [line["id"] for flow in json.loads((self.pack / "decided.json").read_text())["flows"] for line in flow["scenarios"]])


class UnverifiedAssumptionTests(TaskFixture):

    ASSUMPTIONS = [{"id": "A-1-1", "title": "Касса меняет статус", "assumption": "касса ставит Status 3", "system": "касса", "status": "unverified",
                    "severity": "high", "verify_by": "probe-stage"},
                   {"id": "A-1-2", "title": "Redis общий", "assumption": "один инстанс Redis", "system": "redis", "status": "confirmed",
                    "severity": "high", "verify_by": "deploy",
                    "probe": {"environment": "стенд", "result": "один хост Redis", "artifact": "checks/redis.txt"}},
                   {"id": "A-1-3", "title": "Шлюз отвечает быстро", "assumption": "шлюз отвечает за секунду", "system": "шлюз", "status": "unverified",
                    "severity": "high", "verify_by": "accept-risk"},
                   {"id": "A-1-4", "title": "Письмо уходит", "assumption": "почта принимает письмо", "system": "почта", "status": "unverified",
                    "severity": "medium", "verify_by": "docs"}]
    RISK = {"v": "ok", "choice": "risk", "choiceText": "риск принят", "note": "стенда нет, проверим после выкладки"}

    def setUp(self):
        super().setUp()
        (self.spec / "assumptions.yaml").write_text(yaml.safe_dump(self.ASSUMPTIONS, allow_unicode=True, sort_keys=False))
        self.sign([*self.closed_forks(), *[self.signature(item["id"], verdict="approved", **({"accept_risk": True} if item["id"] == "A-1-3" else {}))
                                          for item in self.ASSUMPTIONS]])

    def gate_debt(self):
        return [item["id"] for item in gate.assess(self.spec)["debt"]["assumptions_high"]]

    def test_signed_unverified_high_assumption_goes_to_its_own_queue_section_and_others_stay_signed(self):
        items = self.build_task()

        item = items["A-1-1"]
        self.assertEqual((item["section"], item["queue"], item["queue_flow"], item["unverified"], item["signed"]),
                         ("unverified", True, "unverified", "проба на стенде", "верно, anna 2026-11-01T10:00"))
        self.assertNotIn("readonly", item)
        self.assertEqual([(items[item_id]["section"], items[item_id]["readonly"]) for item_id in ("A-1-2", "A-1-3", "A-1-4")], [("signed", True)] * 3)
        self.assertEqual(self.gate_debt(), ["A-1-1"])
        self.assertIn({"id": "unverified", "title": "Подписано, не проверено", "files": []}, json.loads((self.pack / "tour.json").read_text())["flows"])
        self.assertEqual(validate.validate(self.root, self.pack, "HEAD", self.head).errors, [])

    def test_unverified_assumption_does_not_lock_tests(self):
        items = self.build_task()

        self.assertEqual(self.task_meta()["tests_locked"], False)
        self.assertEqual((items["pin:S-1-1"]["queue"], "locked" in items["pin:S-1-1"]), (True, False))

    def test_requesting_verification_preserves_the_formulation_signature_and_gate_debt(self):
        item = self.build_task()["A-1-1"]
        signed, _, _ = self.approve_task({"A-1-1": {"v": "ok", "choice": "verify", "hash": item["hash"]}})
        entry = next(entry for entry in signed if entry["id"] == "A-1-1")
        self.assertEqual(entry["by"], "anna")
        self.assertNotIn("accept_risk", entry)
        self.assertEqual(self.gate_debt(), ["A-1-1"])

    def test_task_pack_counts_unverified_and_names_them_for_the_agent(self):
        self.build_task()

        self.assertRegex(self.output, r"к подписи \d+ — .*, проверка 0, не проверено 1\n")
        self.assertIn("Допущения high без проверки (1): A-1-1 — проверь и поставь status: confirmed, либо владелец примет риск на странице", self.output)

    def test_accepted_risk_becomes_a_marked_signature_that_closes_gate_debt_and_signs_the_item(self):
        item = self.build_task()["A-1-1"]

        signed, _, _ = self.approve_task({"A-1-1": {**self.RISK, "hash": item["hash"]}})
        rebuilt = self.build_task()["A-1-1"]

        entry = next(entry for entry in signed if entry["id"] == "A-1-1")
        self.assertEqual({key: value for key, value in entry.items() if key != "at"},
                         {"id": "A-1-1", "hash": item["hash"], "by": "kirill", "verdict": "approved", "accept_risk": True, "note": "стенда нет, проверим после выкладки"})
        self.assertEqual(self.gate_debt(), [])
        self.assertEqual((rebuilt["section"], rebuilt["readonly"], rebuilt["signed"]), ("signed", True, f"риск принят, kirill {entry['at']}"))

    def test_next_approve_without_a_verdict_keeps_accepted_risk(self):
        item = self.build_task()["A-1-1"]
        self.approve_task({"A-1-1": {**self.RISK, "hash": item["hash"]}})
        self.build_task()

        signed, _, _ = self.approve_task({"pin:S-1-1": {"v": "ok", "choice": "ok"}})

        self.assertTrue(next(entry for entry in signed if entry["id"] == "A-1-1")["accept_risk"])
        self.assertEqual(self.gate_debt(), [])

    def test_risk_without_a_reason_is_signed_and_closes_debt(self):
        item = self.build_task()["A-1-1"]

        signed, _, _ = self.approve_task({"A-1-1": {**self.RISK, "note": " ", "hash": item["hash"]}})

        entry = next(entry for entry in signed if entry["id"] == "A-1-1")
        self.assertTrue(entry["accept_risk"])
        self.assertNotIn("note", entry)
        self.assertEqual(self.gate_debt(), [])


if __name__ == "__main__":
    unittest.main()
