import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import yaml

from sayso import approvals, gate

SCENARIOS = [{"id": "S-1-1", "title": "Админ возвращает продажу", "given": "продажа оплачена", "when": "админ вызывает возврат",
              "then": "ответ 200", "kind": "new", "risk": "high"},
             {"id": "S-1-2", "title": "Возврат без права отклонён", "given": "нет права", "when": "вызывает возврат",
              "then": "ответ 403", "kind": "guard", "risk": "high"}]
DECISIONS = [{"id": "D-1-1", "title": "Ответ при недоступном Redis", "question": "что отвечать",
              "options": [{"id": "a", "text": "409", "consequence": "как параллельный"}, {"id": "b", "text": "503", "consequence": "ошибка"}],
              "recommendation": "a"}]
ASSUMPTIONS = [{"id": "A-1-1", "title": "Касса меняет Status", "assumption": "касса ставит Status 3 при сборке",
                "severity": "high", "status": "confirmed", "verify_by": "probe-stage"}]
PIN = {"scenario": "S-1-1", "test": {"module": "admin", "suite": "RefundSpec", "name": "S-1-1 возврат"}, "body_hash": "abc",
       "by": "anna", "at": "2026-11-01T10:00", "verdict": "approved"}


class GateTests(unittest.TestCase):

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.spec = Path(self.directory.name) / "spec/changes/KO-1"
        self.spec.mkdir(parents=True)
        self.draft = {"scenario": [dict(item) for item in SCENARIOS], "decision": [dict(item) for item in DECISIONS],
                      "assumption": [dict(item) for item in ASSUMPTIONS]}
        self.signed = {"S-1-1": {"verdict": "approved"}, "D-1-1": {"chosen": "a", "chosen_via": "manual"}, "A-1-1": {"verdict": "approved"}}
        self.pins = [dict(PIN)]

    def tearDown(self):
        self.directory.cleanup()

    def write(self, name, data):
        (self.spec / name).write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False))

    def run_gate(self, *flags):
        for kind, name in approvals.DRAFT_FILES.items():
            self.write(name, self.draft[kind])
        items = {item["id"]: (kind, item) for kind, items in self.draft.items() for item in items}
        self.write("approvals.yaml", [{"id": item_id, "hash": approvals.item_hash(*items[item_id]), "by": "anna", "at": "2026-11-01T10:00", **fields}
                                      for item_id, fields in self.signed.items()])
        self.write("pins.yaml", self.pins)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = gate.main(["--spec", str(self.spec), "--json", *flags])
        return code, json.loads(out.getvalue()) if code != 2 else None

    def ids(self, result, category):
        return [item["id"] for item in result["debt"][category]]

    def test_change_without_debt_passes_with_zero_exit(self):
        code, result = self.run_gate()

        self.assertEqual((code, result["verdict"], result["total"]), (0, "pass", 0))

    def test_abandoned_change_passes_without_debt(self):
        self.signed = {}
        self.write("change.yaml", {"task": "KO-1", "abandoned": {"at": "2026-11-06", "by": "kirill", "reason": "закрыта продуктом"}})

        code, result = self.run_gate()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            gate.main(["--spec", str(self.spec)])

        self.assertEqual((code, result["verdict"], result["total"], result["abandoned"]), (0, "pass", 0, True))
        self.assertTrue(out.getvalue().startswith("Брошено 2026-11-06, kirill: закрыта продуктом — долга нет\n"))

    def test_decision_signed_for_previous_text_is_an_open_fork(self):
        self.signed["D-1-1"]["hash"] = approvals.item_hash("decision", DECISIONS[0])
        self.draft["decision"][0]["question"] = "что отвечать клиенту"

        code, result = self.run_gate()

        self.assertEqual((code, result["verdict"]), (1, "fail"))
        self.assertEqual(result["debt"]["forks"], [{"id": "D-1-1", "title": "Ответ при недоступном Redis"}])

    def test_unsigned_scenario_is_debt_but_unsigned_guard_is_not(self):
        del self.signed["S-1-1"]

        _, result = self.run_gate()

        self.assertEqual(self.ids(result, "unsigned"), ["S-1-1"])

    def test_scenario_of_dropped_branch_needs_no_signature_or_test(self):
        del self.signed["S-1-1"]
        self.draft["scenario"][0]["requires"] = {"decision": "D-1-1", "option": "b"}

        code, result = self.run_gate()

        self.assertEqual((code, result["verdict"]), (0, "pass"))

    def test_provisional_signature_is_debt(self):
        self.signed["D-1-1"].update(provisional=True, question="Нужен ли 409?")

        _, result = self.run_gate()

        self.assertEqual(result["debt"]["provisional"], [{"id": "D-1-1", "title": "Ответ при недоступном Redis", "question": "Нужен ли 409?"}])

    def test_hidden_claims_and_new_decisions_from_compare_are_debt(self):
        compare = self.spec.parent / "compare.yaml"
        compare.write_text(yaml.safe_dump({"claims": [{"id": "c1", "status": "hidden", "note": "кэш на минуту"}, {"id": "c2", "status": "ordered"}],
                                           "decisions": [{"id": "d1", "status": "new", "note": "ретрай трижды"}, {"id": "d2", "status": "decided"}]},
                                          allow_unicode=True))

        _, result = self.run_gate("--compare", str(compare))

        self.assertEqual([(item["id"], item["title"]) for item in result["debt"]["hidden"]], [("c1", "кэш на минуту"), ("d1", "ретрай трижды")])

    def test_survived_and_broken_mutations_are_debt_and_killed_is_not(self):
        runs = self.spec.parent / "runs/1"
        runs.mkdir(parents=True)
        (runs / "mutations.json").write_text(json.dumps({"items": [
            {"id": "m1", "claim": "S-1-1", "file": "A.scala", "old": "a", "new": "b", "status": "killed"},
            {"id": "m2", "claim": "S-1-1", "file": "A.scala", "old": "c", "new": "d", "status": "survived"},
            {"id": "m3", "claim": "S-1-1", "file": "A.scala", "old": "e", "new": "f", "status": "broken"}]}))

        _, result = self.run_gate("--mutations", str(runs.parent))

        self.assertEqual([(item["id"], item["status"]) for item in result["debt"]["survived"]], [("m2", "survived"), ("m3", "broken")])

    def test_survived_mutation_classed_equivalent_is_not_debt_but_real_and_unclassed_are(self):
        runs = self.spec.parent / "runs/1"
        runs.mkdir(parents=True)
        (runs / "mutations.json").write_text(json.dumps({"items": [
            {"id": "m1", "claim": "S-1-1", "file": "A.scala", "old": "a", "new": "b", "status": "survived", "class": "equivalent", "why": "тот же ответ"},
            {"id": "m2", "claim": "S-1-1", "file": "A.scala", "old": "c", "new": "d", "status": "survived", "class": "real"},
            {"id": "m3", "claim": "S-1-1", "file": "A.scala", "old": "e", "new": "f", "status": "survived"}]}, ensure_ascii=False))

        _, result = self.run_gate("--mutations", str(runs.parent))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            gate.main(["--spec", str(self.spec), "--mutations", str(runs.parent)])

        self.assertEqual(self.ids(result, "survived"), ["m2", "m3"])
        self.assertEqual([(item["id"], item["class"]) for item in result["triaged"]], [("m1", "equivalent")])
        self.assertIn("m2  survived, тест не защищает, S-1-1", out.getvalue())
        self.assertIn("m1  survived, эквивалентная: тот же ответ, S-1-1", out.getvalue())

    def test_unconfirmed_high_assumption_is_debt_unless_owner_accepted_the_risk(self):
        self.draft["assumption"][0]["status"] = "unverified"
        _, unverified = self.run_gate()
        self.draft["assumption"][0]["verify_by"] = "accept-risk"

        _, accepted = self.run_gate()

        self.assertEqual(self.ids(unverified, "assumptions_high"), ["A-1-1"])
        self.assertEqual(self.ids(accepted, "assumptions_high"), [])

    def test_signature_with_accepted_risk_closes_unverified_high_assumption_whatever_its_verify_by(self):
        self.draft["assumption"][0]["status"] = "unverified"
        self.signed["A-1-1"].update(accept_risk=True, note="стенда нет")

        _, result = self.run_gate()

        self.assertEqual(self.ids(result, "assumptions_high"), [])

    def test_high_scenario_whose_test_signature_is_stale_is_unpinned(self):
        self.pins[0]["stale"] = True

        _, result = self.run_gate()

        self.assertEqual(self.ids(result, "unpinned_high"), ["S-1-1"])

    def test_debt_fully_under_waiver_gives_concerns_and_stays_in_output(self):
        self.pins = []
        self.write("waivers.yaml", [{"id": "S-1-1", "by": "anna", "at": "2026-11-02", "reason": "тест в следующей задаче"}])

        code, result = self.run_gate()

        self.assertEqual((code, result["verdict"], result["total"]), (0, "concerns", 1))
        self.assertEqual(result["waived"], [{"id": "S-1-1", "reason": "тест в следующей задаче"}])

    def test_fail_on_concerns_exits_with_one_on_waived_debt(self):
        self.pins = []
        self.write("waivers.yaml", [{"id": "S-1-1", "by": "anna", "at": "2026-11-02", "reason": "тест в следующей задаче"}])

        code, result = self.run_gate("--fail-on", "concerns")

        self.assertEqual((code, result["verdict"]), (1, "concerns"))

    def test_waiver_without_reason_is_a_command_error(self):
        self.write("waivers.yaml", [{"id": "S-1-1", "by": "anna", "at": "2026-11-02"}])

        code, _ = self.run_gate()

        self.assertEqual(code, 2)

    def test_out_writes_the_same_json_as_stdout(self):
        out = self.spec.parent / "gate/gate.json"
        del self.signed["D-1-1"]

        _, result = self.run_gate("--out", str(out))

        self.assertEqual(json.loads(out.read_text()), result)

    def test_text_report_lists_only_non_empty_categories_with_waiver_reason(self):
        self.pins = []
        self.write("waivers.yaml", [{"id": "S-1-1", "by": "anna", "at": "2026-11-02", "reason": "тест позже"}])
        self.run_gate()

        with contextlib.redirect_stdout(io.StringIO()) as out:
            gate.main(["--spec", str(self.spec)])

        self.assertEqual(out.getvalue().splitlines(), ["Вердикт: concerns, долг 1, под waiver 1", "Тесты high-сценариев без подписи (1):",
                                                       "  S-1-1  Админ возвращает продажу — waiver: тест позже"])


    def add_low_assumption(self, **fields):
        self.draft["assumption"].append({"id": "A-1-2", "title": "Фронт читает новое поле", "assumption": "фронт читает refundedAt",
                                         "severity": "low", "status": "confirmed", "verify_by": "docs", **fields})

    def test_passing_verify_command_is_reported_ok_and_adds_no_debt(self):
        self.draft["assumption"][0]["verify"] = {"command": "printf 'count\\n0\\n'", "expect": "0"}

        code, result = self.run_gate("--verify")

        self.assertEqual((code, result["verdict"]), (0, "pass"))
        self.assertEqual([(check["id"], check["ok"], check["tail"]) for check in result["verified"]], [("A-1-1", True, "count\n0")])

    def test_high_assumption_whose_expect_is_missing_is_debt_despite_confirmed_and_accepted_risk(self):
        self.draft["assumption"][0].update(verify={"command": "echo 5", "expect": "0"}, verify_by="accept-risk")

        code, result = self.run_gate("--verify")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            gate.main(["--spec", str(self.spec), "--verify"])

        self.assertEqual((code, result["verdict"]), (1, "fail"))
        self.assertEqual(result["debt"]["assumptions_high"],
                         [{"id": "A-1-1", "title": "Касса меняет Status", "status": "confirmed", "verify": "failed"}])
        self.assertIn("  A-1-1  не прошла: 5", out.getvalue())

    def test_failed_verify_of_not_high_assumption_is_only_reported(self):
        self.add_low_assumption(verify={"command": "exit 3"})

        code, result = self.run_gate("--verify")

        self.assertEqual((code, result["verdict"]), (0, "pass"))
        self.assertEqual([(check["id"], check["ok"], check["tail"]) for check in result["verified"]], [("A-1-2", False, "код завершения 3")])

    def test_verify_command_over_timeout_fails_without_command_error(self):
        self.draft["assumption"][0]["verify"] = {"command": "sleep 5"}

        with mock.patch.object(gate, "VERIFY_TIMEOUT", 0.2):
            code, result = self.run_gate("--verify")

        self.assertEqual(code, 1)
        self.assertEqual([(check["id"], check["ok"], check["tail"]) for check in result["verified"]], [("A-1-1", False, "таймаут 0.2 с")])
        self.assertLess(result["verified"][0]["took"], 5)
        self.assertEqual(self.ids(result, "assumptions_high"), ["A-1-1"])

    def test_without_verify_flag_commands_are_not_run(self):
        marker = Path(self.directory.name) / "ran"
        self.draft["assumption"][0]["verify"] = {"command": f"touch {marker}"}

        code, result = self.run_gate()

        self.assertEqual(code, 0)
        self.assertNotIn("verified", result)
        self.assertFalse(marker.exists())

    def test_verify_does_not_change_signature_hash(self):
        assumption = dict(ASSUMPTIONS[0])

        self.assertEqual(approvals.item_hash("assumption", {**assumption, "verify": {"command": "true", "expect": "0"}}),
                         approvals.item_hash("assumption", assumption))


if __name__ == "__main__":
    unittest.main()
