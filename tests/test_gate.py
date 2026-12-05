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
                "severity": "high", "status": "confirmed", "verify_by": "probe-stage",
                "probe": {"environment": "кассовый стенд", "result": "Status стал 3", "artifact": "checks/order-status.json"}}]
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

    def points(self, result, category):
        return [{key: value for key, value in item.items() if key != "fingerprint"} for item in result["debt"][category]]

    def waive(self, category="unpinned_high", reason="тест в следующей задаче", **fields):
        _, result = self.run_gate()
        item = result["debt"][category][0]
        waiver = {"id": item["id"], "category": category, "fingerprint": item["fingerprint"],
                  "by": "anna", "at": "2026-11-02", "reason": reason, **fields}
        self.write("waivers.yaml", [waiver])
        return waiver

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
        self.assertTrue(out.getvalue().startswith("Брошено 2026-11-06, kirill: закрыта продуктом — проверки долга пропущены\n"))
        self.assertTrue(all(check["status"] == "skipped_abandoned" for check in result["scope"].values()))

    def test_decision_signed_for_previous_text_is_an_open_fork(self):
        self.signed["D-1-1"]["hash"] = approvals.item_hash("decision", DECISIONS[0])
        self.draft["decision"][0]["question"] = "что отвечать клиенту"

        code, result = self.run_gate()

        self.assertEqual((code, result["verdict"]), (1, "fail"))
        self.assertEqual(self.points(result, "forks"), [{"id": "D-1-1", "title": "Ответ при недоступном Redis"}])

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

        self.assertEqual(self.points(result, "provisional"), [{"id": "D-1-1", "title": "Ответ при недоступном Redis", "question": "Нужен ли 409?"}])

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

    def test_selecting_accept_risk_as_a_method_does_not_waive_an_assumption(self):
        self.draft["assumption"][0]["status"] = "unverified"
        _, unverified = self.run_gate()
        self.draft["assumption"][0]["verify_by"] = "accept-risk"

        _, planned = self.run_gate()

        self.assertEqual(self.ids(unverified, "assumptions_high"), ["A-1-1"])
        self.assertEqual(self.ids(planned, "assumptions_high"), ["A-1-1"])

    def test_runtime_confirmation_needs_an_observation_from_the_expected_environment(self):
        item = self.draft["assumption"][0]
        item["verification_plan"] = {"environment": "кассовый стенд"}
        for field in ("environment", "result", "artifact"):
            with self.subTest(field=field):
                item["probe"] = {k: v for k, v in ASSUMPTIONS[0]["probe"].items() if k != field}
                code, result = self.run_gate()
                self.assertEqual(code, 1)
                debt, = self.points(result, "assumptions_high")
                self.assertEqual(debt["status"], "unverified")
                self.assertIn(f"probe.{field}", debt["reason"])
        item["probe"] = {**ASSUMPTIONS[0]["probe"], "environment": "локальный mock"}
        self.assertEqual(self.run_gate()[0], 1)
        item["probe"]["environment"] = "кассовый стенд"
        self.assertEqual(self.run_gate()[0], 0)

    def test_disproved_claim_stays_in_debt_despite_older_owner_decisions(self):
        self.draft["assumption"][0]["status"] = "contradicted"
        for signature in ({"verdict": "approved", "accept_risk": True}, {"verdict": "rejected"}):
            with self.subTest(signature=signature):
                self.signed["A-1-1"] = signature
                code, result = self.run_gate()
                self.assertEqual(code, 1)
                self.assertEqual(result["debt"]["assumptions_high"][0]["status"], "contradicted")

    def test_mock_source_cannot_establish_an_external_outcome_even_with_a_complete_probe(self):
        item = self.draft["assumption"][0]
        for source in ("тест-заглушка", "mock", "stub", "нет"):
            with self.subTest(source=source):
                item["source"] = source
                code, result = self.run_gate()
                self.assertEqual(code, 1)
                self.assertEqual(result["debt"]["assumptions_high"][0]["status"], "unverified")

    def test_documented_contract_does_not_require_a_runtime_probe_when_a_plan_exists(self):
        item = self.draft["assumption"][0]
        item.pop("probe")
        item["verification_plan"] = {"kind": "contract", "environment": "портал вендора", "owner": "агент"}
        for method, source, evidence in (("docs", "документ", "API v3 §3.2"),
                                         ("ask-vendor", "вендор", "Ответ ВТБ в обращении #42"),
                                         ("code", "тест-заглушка", "Локальный тест формы запроса в checks/client.xml")):
            with self.subTest(method=method):
                item.update(verify_by=method, source=source, evidence=evidence)
                self.assertEqual(self.run_gate()[0], 0)
                item["evidence"] = ""
                self.assertEqual(self.run_gate()[0], 1)

    def test_bank_runtime_plan_cannot_be_confirmed_with_client_code_or_a_vendor_promise(self):
        item = self.draft["assumption"][0]
        item.pop("probe")
        item.update(verification_plan={"environment": "Стенд ВТБ"}, source="code", verify_by="ask-vendor",
                    evidence="клиент проверяет ответ ok")
        self.assertEqual(self.run_gate()[0], 1)
        item["verification_plan"]["kind"] = "contract"
        self.assertEqual(self.run_gate()[0], 1)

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
        waiver = self.waive()

        code, result = self.run_gate()

        self.assertEqual((code, result["verdict"], result["total"]), (0, "concerns", 1))
        self.assertEqual(result["waived"], [{key: waiver[key] for key in ("id", "category", "fingerprint", "reason")}])
        self.assertEqual(result["inactive_waivers"], [])

    def test_fail_on_concerns_exits_with_one_on_waived_debt(self):
        self.pins = []
        self.waive()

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
        waiver = self.waive(reason="тест позже")
        self.run_gate()

        with contextlib.redirect_stdout(io.StringIO()) as out:
            gate.main(["--spec", str(self.spec)])

        self.assertEqual(out.getvalue().splitlines()[0], "Вердикт: concerns, долг 1, под waiver 1")
        self.assertIn("Область проверок:\n", out.getvalue())
        self.assertIn("Тесты high-сценариев без подписи (1):\n", out.getvalue())
        self.assertIn(f"  S-1-1  Админ возвращает продажу — waiver: тест позже [category=unpinned_high, fingerprint={waiver['fingerprint']}]", out.getvalue())
        self.assertNotIn("Развилки без действующей подписи (0)", out.getvalue())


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
        self.assertEqual(self.points(result, "assumptions_high"),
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

    def test_saved_failed_check_remains_debt_until_a_new_check_passes(self):
        marker = Path(self.directory.name) / "paid"
        self.draft["assumption"][0]["verify"] = {"command": f"test -f {marker}"}
        _, verified = self.run_gate("--verify")
        marker.touch()
        with mock.patch.object(gate, "run_check", side_effect=AssertionError("unexpected execution")):
            code, cached = self.run_gate()
        self.assertEqual((code, self.ids(cached, "assumptions_high")), (1, ["A-1-1"]))
        self.assertEqual(cached["last_verified"], verified["verified"])
        self.assertRegex(cached["last_verified"][0]["fingerprint"], r"^[0-9a-f]{64}$")
        self.assertIn("Последняя проверка A-1-1 не прошла", gate.report(cached))
        self.assertEqual(self.run_gate("--verify")[0], 0)
        code, refreshed = self.run_gate()
        self.assertEqual(code, 0)
        self.assertTrue(refreshed["last_verified"][0]["ok"])

    def test_changed_claim_command_and_expect_each_require_a_new_check(self):
        item = self.draft["assumption"][0]
        item["verify"] = {"command": "echo 1", "expect": "1"}
        _, first = self.run_gate("--verify")
        for change in ({"assumption": "касса ставит Status 4"}, {"verify": {"command": "echo 1 ", "expect": "1"}},
                       {"verify": {"command": "echo 1", "expect": "2"}}):
            with self.subTest(change=change), mock.patch.dict(item, change):
                code, current = self.run_gate()
                self.assertEqual((code, current["debt"]["assumptions_high"][0]["verify"]), (1, "stale"))
                self.assertEqual(current["last_verified"], [{**first["verified"][0], "stale": True}])
                self.assertIn("нужна повторная проверка", gate.report(current))
        self.assertEqual(self.run_gate()[0], 0)

    def test_unreadable_verification_history_is_visible_and_an_explicit_run_repairs_it(self):
        self.draft["assumption"][0]["verify"] = {"command": "exit 3"}
        self.assertEqual(self.run_gate("--verify")[0], 1)
        saved = next(self.spec.rglob("last.json"))
        saved.write_text("{")
        with contextlib.redirect_stderr(io.StringIO()) as error:
            self.assertEqual(self.run_gate()[0], 2)
        self.assertIn(str(saved), error.getvalue())
        self.assertEqual(self.run_gate("--verify")[0], 1)
        self.assertEqual(self.run_gate()[1]["last_verified"][0]["ok"], False)

    def test_scope_distinguishes_omitted_sources_from_empty_checks(self):
        _, omitted = self.run_gate()
        compare = self.spec / "compare.yaml"
        compare.write_text("claims: []\ndecisions: []\n")
        mutations = self.spec / "mutations.json"
        mutations.write_text('{"items": []}')

        _, empty = self.run_gate("--compare", str(compare), "--mutations", str(mutations), "--verify")

        for key in ("compare", "mutations"):
            self.assertEqual((omitted["scope"][key]["status"], omitted["scope"][key]["items"]), ("not_provided", None))
            self.assertEqual((empty["scope"][key]["status"], empty["scope"][key]["items"]), ("empty", 0))
        self.assertEqual(omitted["scope"]["verify"]["status"], "not_requested")
        self.assertEqual(empty["scope"]["verify"]["status"], "empty")
        self.assertEqual(empty["verified"], [])
        self.assertIn("compare (hidden): не передано — не проверялось", gate.report(omitted))
        self.assertIn("compare (hidden): проверено, пусто; записей 0", gate.report(empty))
        self.assertIn("verify: проверено, пусто; записей 0", gate.report(empty))

    def test_scope_counts_checked_sources_not_only_debt(self):
        compare = self.spec / "compare.yaml"
        compare.write_text("claims: [{id: c1, status: ordered}]\n")
        mutations = self.spec / "mutations.json"
        mutations.write_text('{"items": [{"id": "m1", "status": "killed"}]}')

        code, result = self.run_gate("--compare", str(compare), "--mutations", str(mutations))

        self.assertEqual((code, result["total"]), (0, 0))
        for key in ("compare", "mutations"):
            self.assertEqual((result["scope"][key]["status"], result["scope"][key]["items"]), ("checked", 1))
        self.assertEqual(result["scope"]["spec"]["categories"], gate.SPEC_CATEGORIES)

    def test_scope_distinguishes_absent_spec_files_from_explicit_empty_lists(self):
        self.write("scenarios.yaml", [])

        absent = gate.assess(self.spec)
        self.write("decisions.yaml", [])
        present = gate.assess(self.spec)

        self.assertEqual(absent["scope"]["spec"]["sources"]["decisions.yaml"], {"status": "absent", "items": 0})
        self.assertEqual(present["scope"]["spec"]["sources"]["decisions.yaml"], {"status": "empty", "items": 0})
        self.assertIn("decisions.yaml: отсутствует", gate.report(absent))
        self.assertIn("decisions.yaml: 0", gate.report(present))
        self.assertEqual((absent["verdict"], present["verdict"]), ("pass", "pass"))

    def test_abandoned_skips_optional_inputs_waivers_and_verify(self):
        self.write("change.yaml", {"abandoned": {"reason": "не нужна"}})
        self.write("waivers.yaml", [{"id": "legacy-without-reason"}])
        marker = self.spec / "ran"
        self.draft["assumption"][0]["verify"] = {"command": f"touch {marker}"}
        missing = self.spec / "missing"

        code, result = self.run_gate("--compare", str(missing), "--mutations", str(missing), "--verify")

        self.assertEqual((code, result["verdict"]), (0, "pass"))
        self.assertTrue(all(check["status"] == "skipped_abandoned" for check in result["scope"].values()))
        self.assertNotIn("verified", result)
        self.assertNotIn("sources", result["scope"]["spec"])
        self.assertFalse(marker.exists())
        self.assertEqual(gate.report(result).count("пропущено: задача брошена"), 4)

    def test_missing_explicit_optional_input_is_an_error_not_an_empty_check(self):
        for flag in ("--compare", "--mutations"):
            with self.subTest(flag=flag), contextlib.redirect_stderr(io.StringIO()):
                code, _ = self.run_gate(flag, str(self.spec / "missing"))
            self.assertEqual(code, 2)

    def test_legacy_waiver_never_covers_debt_and_keeps_reason_with_migration(self):
        self.pins = []
        self.write("waivers.yaml", [{"id": "S-1-1", "by": "anna", "at": "2026-11-02", "reason": "тест позже"}])

        code, result = self.run_gate()

        self.assertEqual((code, result["verdict"], result["waived"]), (1, "fail", []))
        old = result["inactive_waivers"][0]
        self.assertEqual((old["status"], old["reason"]), ("legacy", "тест позже"))
        current = old["current"][0]
        self.assertEqual(current, {"id": "S-1-1", "category": "unpinned_high", "fingerprint": result["debt"]["unpinned_high"][0]["fingerprint"]})
        text = gate.report(result)
        self.assertIn("legacy: нет category или fingerprint", text)
        self.assertIn("прежняя причина: тест позже", text)
        self.assertIn(f"category=unpinned_high, fingerprint={current['fingerprint']}; заново укажите by, at, reason", text)
        self.assertIn("Владелец: перепроверьте пункт", text)

    def test_legacy_waiver_with_unquoted_yaml_date_stays_json_serializable(self):
        self.pins = []
        (self.spec / "waivers.yaml").write_text("- id: S-1-1\n  by: anna\n  at: 2026-11-02\n  reason: later\n")

        code, result = self.run_gate()

        self.assertEqual((code, result["inactive_waivers"][0]["at"]), (1, "2026-11-02"))

    def test_semantic_change_beyond_title_invalidates_waiver(self):
        self.pins = []
        old = self.waive()
        self.draft["scenario"][0]["then"] = "ответ 202"

        code, result = self.run_gate()

        self.assertEqual((code, result["verdict"], result["waived"]), (1, "fail", []))
        self.assertEqual(result["debt"]["unpinned_high"][0]["title"], SCENARIOS[0]["title"])
        self.assertNotEqual(result["debt"]["unpinned_high"][0]["fingerprint"], old["fingerprint"])
        self.assertEqual((result["inactive_waivers"][0]["status"], result["inactive_waivers"][0]["reason"]), ("stale", old["reason"]))

    def test_waiver_cannot_move_to_another_category_for_same_id(self):
        self.pins = []
        self.waive()
        del self.signed["S-1-1"]

        code, result = self.run_gate()

        self.assertEqual((code, result["verdict"], result["waived"]), (1, "fail", []))
        self.assertEqual(result["inactive_waivers"][0]["current"][0]["category"], "unsigned")

    def test_waiver_covers_only_one_of_multiple_categories_for_same_id(self):
        self.signed["D-1-1"] = {"provisional": True, "question": "что выбрать?"}
        self.waive("forks")

        code, result = self.run_gate()

        self.assertEqual((code, result["verdict"], result["total"]), (1, "fail", 2))
        self.assertEqual([item["category"] for item in result["waived"]], ["forks"])
        provisional_line = next(line for line in gate.report(result).splitlines() if "category=provisional" in line)
        self.assertNotIn("— waiver:", provisional_line)

    def test_owner_can_replace_stale_waiver_after_review(self):
        self.pins = []
        old = self.waive()
        self.draft["scenario"][0]["then"] = "ответ 202"
        self.waive(reason="новый ответ принимаю до KO-2")

        code, result = self.run_gate()

        self.assertEqual((code, result["verdict"], result["inactive_waivers"]), (0, "concerns", []))
        self.assertNotEqual(result["waived"][0]["fingerprint"], old["fingerprint"])

    def test_yaml_key_order_does_not_invalidate_waiver(self):
        self.pins = []
        self.waive()
        self.draft["scenario"][0] = dict(reversed(list(self.draft["scenario"][0].items())))

        code, result = self.run_gate()

        self.assertEqual((code, result["verdict"], result["inactive_waivers"]), (0, "concerns", []))

    def test_compare_and_mutation_waivers_are_bound_through_cli(self):
        compare = self.spec / "compare.yaml"
        compare.write_text("claims: [{id: c1, status: hidden, note: cache}]\n")
        mutations = self.spec / "mutations.json"
        mutations.write_text('{"items": [{"id": "m1", "file": "A.py", "old": "a", "new": "b", "claim": "S-1-1", "status": "survived"}]}')
        flags = ("--compare", str(compare), "--mutations", str(mutations))
        _, original = self.run_gate(*flags)
        self.write("waivers.yaml", [{"id": item["id"], "category": category, "fingerprint": item["fingerprint"], "reason": "принимаю до KO-2"}
                                    for category, items in original["debt"].items() for item in items])

        code, accepted = self.run_gate(*flags)
        compare.write_text("claims: [{id: c1, status: hidden, note: retry}]\n")
        changed_code, changed = self.run_gate(*flags)

        self.assertEqual((code, accepted["verdict"], len(accepted["waived"])), (0, "concerns", 2))
        self.assertEqual((changed_code, changed["verdict"]), (1, "fail"))
        self.assertEqual([item["category"] for item in changed["waived"]], ["survived"])
        self.assertEqual(changed["inactive_waivers"][0]["status"], "stale")

    def test_assumption_verify_command_change_invalidates_waiver(self):
        self.draft["assumption"][0]["status"] = "unverified"
        self.waive("assumptions_high")
        self.draft["assumption"][0]["verify"] = {"command": "exit 2"}

        code, result = self.run_gate()

        self.assertEqual((code, result["inactive_waivers"][0]["status"]), (1, "stale"))

    def test_pin_body_change_invalidates_waiver_without_scenario_change(self):
        self.pins[0]["stale"] = True
        self.waive()
        self.pins[0]["body_hash"] = "changed"

        code, result = self.run_gate()

        self.assertEqual((code, result["inactive_waivers"][0]["status"]), (1, "stale"))

    def test_provisional_question_change_invalidates_waiver(self):
        self.signed["D-1-1"].update(provisional=True, question="409?")
        self.waive("provisional")
        self.signed["D-1-1"]["question"] = "503?"

        code, result = self.run_gate()

        self.assertEqual((code, result["inactive_waivers"][0]["status"]), (1, "stale"))

    def test_provisional_choice_change_invalidates_waiver(self):
        self.signed["D-1-1"].update(provisional=True, question="какой ответ?")
        self.waive("provisional")
        self.signed["D-1-1"]["chosen"] = "b"

        code, result = self.run_gate()

        self.assertEqual((code, result["inactive_waivers"][0]["status"]), (1, "stale"))

    def test_partial_legacy_waiver_does_not_cover_debt(self):
        self.pins = []
        waiver = self.waive()
        for missing in ("category", "fingerprint"):
            with self.subTest(missing=missing):
                self.write("waivers.yaml", [{key: value for key, value in waiver.items() if key != missing}])

                code, result = self.run_gate()

                self.assertEqual((code, result["inactive_waivers"][0]["status"]), (1, "legacy"))

    def test_compare_underlying_fields_not_only_note_bind_waiver(self):
        item = {"id": "c1", "status": "hidden", "note": "кэш на минуту", "scenario": "S-1-1"}
        first = gate.hidden([("claims", item)])[0]
        second = gate.hidden([("claims", {**item, "scenario": "S-1-2"})])[0]
        result = gate.verdict({"hidden": [second]}, [{"id": "c1", "category": "hidden", "fingerprint": first["fingerprint"], "reason": "позже"}])

        self.assertEqual((result["verdict"], result["inactive_waivers"][0]["status"]), ("fail", "stale"))
        self.assertEqual(first["title"], second["title"])

    def test_mutation_patch_change_invalidates_waiver_with_same_id_and_claim(self):
        item = {"id": "m1", "claim": "S-1-1", "file": "A.py", "old": "a", "new": "b", "status": "survived"}
        first = gate.survived([item])[0]
        second = gate.survived([{**item, "new": "c"}])[0]
        result = gate.verdict({"survived": [second]}, [{"id": "m1", "category": "survived", "fingerprint": first["fingerprint"], "reason": "позже"}])

        self.assertEqual((result["verdict"], result["inactive_waivers"][0]["status"]), ("fail", "stale"))
        self.assertEqual(first["title"], second["title"])

    def test_mutation_run_counters_do_not_invalidate_waiver(self):
        item = {"id": "m1", "claim": "S-1-1", "file": "A.py", "old": "a", "new": "b", "status": "survived", "passed": 10}

        first = gate.survived([item])[0]
        second = gate.survived([{**item, "passed": 11, "failed": 0, "killers": []}])[0]

        self.assertEqual(first["fingerprint"], second["fingerprint"])

    def test_unmatched_waiver_keeps_previous_reason_without_claiming_it_is_current(self):
        self.pins = []
        self.waive()
        self.pins = [dict(PIN)]

        code, result = self.run_gate()

        self.assertEqual((code, result["verdict"], result["waived"]), (0, "pass", []))
        self.assertEqual(result["inactive_waivers"][0]["status"], "unmatched")
        self.assertIn("прежняя причина: тест в следующей задаче", gate.report(result))

    def test_invalid_waiver_category_or_fingerprint_has_actionable_error(self):
        for fields, message in (({"category": "other"}, "category должна быть"),
                                 ({"fingerprint": "abc"}, "скопируйте fingerprint")):
            with self.subTest(fields=fields), contextlib.redirect_stderr(io.StringIO()) as out:
                self.write("waivers.yaml", [{"id": "S-1-1", "reason": "позже", **fields}])
                code, _ = self.run_gate()
            self.assertEqual(code, 2)
            self.assertIn(message, out.getvalue())

    def test_verify_does_not_change_signature_hash(self):
        assumption = dict(ASSUMPTIONS[0])

        self.assertEqual(approvals.item_hash("assumption", {**assumption, "verify": {"command": "true", "expect": "0"}}),
                         approvals.item_hash("assumption", assumption))


if __name__ == "__main__":
    unittest.main()
