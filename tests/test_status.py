import contextlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest import mock

import yaml

from sayso import approvals, freshness, gate, respond, rounds, serve, status, validate

SCENARIOS = [{"id": "S-1-1", "title": "Админ возвращает продажу", "given": "продажа оплачена", "when": "админ вызывает возврат",
              "then": "ответ 200", "kind": "new", "risk": "high"},
             {"id": "S-1-2", "title": "Возврат без права отклонён", "given": "нет права", "when": "вызывает возврат",
              "then": "ответ 403", "kind": "guard", "risk": "high"}]
DECISIONS = [{"id": "D-1-1", "title": "Ответ при недоступном Redis", "question": "что отвечать",
              "options": [{"id": "a", "text": "409", "consequence": "как параллельный"}, {"id": "b", "text": "503", "consequence": "ошибка"}],
              "recommendation": "a", "raised": "implementation", "implemented": "a", "blocking": False},
             {"id": "D-1-2", "title": "Блокирующая развилка", "question": "что делать",
              "options": [{"id": "a", "text": "так", "consequence": "одно"}, {"id": "b", "text": "иначе", "consequence": "другое"}],
              "recommendation": "a", "raised": "implementation", "blocking": True}]
PIN = {"scenario": "S-1-1", "test": {"module": "admin", "suite": "RefundSpec", "name": "S-1-1 возврат"}, "body_hash": "abc",
       "by": "anna", "at": "2026-11-01T10:00", "verdict": "approved"}


class StatusTests(unittest.TestCase):

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.git("init", "-q")
        (self.root / "a.txt").write_text("a\n")
        self.commit()
        self.spec = self.root / "spec/changes/KO-1"
        self.spec.mkdir(parents=True)
        self.write("change.yaml", {"task": "KO-1"})
        self.write("scenarios.yaml", SCENARIOS)
        self.write("decisions.yaml", DECISIONS)
        self.signed = {"S-1-1": {"verdict": "approved"}, "D-1-1": {"chosen": "a", "chosen_via": "manual"},
                       "D-1-2": {"chosen": "a", "chosen_via": "recommendation"}}

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.root), *args], capture_output=True, text=True, check=True).stdout

    def commit(self):
        self.git("add", ".")
        self.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "next")
        return self.git("rev-parse", "HEAD").strip()

    def write(self, name, data):
        (self.spec / name).write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False))

    def sign(self):
        items = {item["id"]: (kind, item) for kind, items in (("scenario", SCENARIOS), ("decision", DECISIONS)) for item in items}
        self.write("approvals.yaml", [{"id": item_id, "hash": approvals.item_hash(*items[item_id]), "by": "anna", "at": "2026-11-01T10:00", **fields}
                                      for item_id, fields in self.signed.items()])

    def make_pack(self):
        pack = self.root / "local/review-pack/ko-1"
        pack.mkdir(parents=True)
        (pack / "pack.json").write_text(json.dumps({"title": "KO-1", "head": self.git("rev-parse", "HEAD").strip(), "task": True}))
        saved = {"spec": str(self.spec), "journal": str(self.root / "journal.yaml"),
                 "repo": str(self.root), "mutations": "", "rework_done": ""}
        (pack / "pack.yaml").write_text(yaml.safe_dump(saved))
        self.capture_pack(pack, saved)
        return pack

    def capture_pack(self, pack, saved):
        for name in freshness.TASK_OUTPUTS:
            if not (pack / name).exists():
                rounds.write_json(pack / name, {})
        captured = {**freshness.capture(saved), "outputs": {name: freshness.digest(pack / name) for name in freshness.TASK_OUTPUTS}}
        rounds.write_json(pack / freshness.MANIFEST, captured)
        (pack / "page.html").write_text("<main>KO-1</main>")
        rounds.write_json(pack / "data.json", {"title": "KO-1"})
        freshness.publish_page(pack, captured, pack / "page.html")

    def status(self, *flags):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = status.main([*flags, "--json"])
        self.assertEqual(code, 0)
        return json.loads(out.getvalue())

    def test_requested_external_check_survives_reload_and_leaves_queue_after_observation(self):
        assumption = {"id": "A-1-1", "system": "банк", "assumption": "банк возвращает одну позицию",
                      "severity": "high", "verify_by": "probe-stage", "status": "unverified",
                      "verification_plan": {"environment": "песочница", "owner": "исполнитель", "expected": "одна позиция"}}
        self.write("assumptions.yaml", [assumption])
        pack = self.make_pack()
        rounds.write_json(pack / "verdicts.json", {"A-1-1": {"v": "ok", "choice": "verify", "hash": approvals.item_hash("assumption", assumption)}})
        facts = self.status("--pack", str(pack))
        self.assertEqual(facts["verification_queue"][0]["expected"], "одна позиция")
        self.assertIn("требует проверки", status.report(facts))
        self.assertEqual(facts["counts"]["assumptions"]["high_unconfirmed"], 1)
        self.write("assumptions.yaml", [{**assumption, "assumption": "новое утверждение"}])
        self.assertEqual(self.status("--pack", str(pack))["verification_queue"], [])
        observed = {**assumption, "status": "confirmed", "evidence": "проверена корзина",
                    "probe": {"environment": "песочница", "result": "одна позиция", "artifact": "refund.json"}}
        self.write("assumptions.yaml", [observed])
        closed = self.status("--pack", str(pack))
        self.assertEqual(closed["verification_queue"], [])
        self.assertEqual(closed["counts"]["assumptions"]["high_unconfirmed"], 0)
        self.write("assumptions.yaml", [{**observed, "status": "contradicted"}])
        self.assertEqual(self.status("--pack", str(pack))["verification_queue"][0]["outcome"], "contradicted")

    def test_spec_without_signatures_is_in_intake(self):
        facts = self.status("--spec", str(self.spec))

        self.assertEqual((facts["task"], facts["phase"]), ("KO-1", "intake"))
        self.assertEqual(facts["counts"]["scenarios"], {"total": 2, "signed": 0, "unsigned": 1, "guard": 1})

    def test_status_names_page_warnings_and_reports_damaged_diagnostics(self):
        pack = self.make_pack()
        path = pack / "page-check.json"
        rounds.write_json(path, {"head": "abc", "errors": [], "warnings": [{"where": "claims", "message": "check"}]})
        facts = self.status("--pack", str(pack))
        self.assertEqual(facts["pack"]["validation"][path.name], {"head": "abc", "errors": 0, "warnings": 1, "path": str(path)})
        rounds.write_json(path, ["broken"])
        with contextlib.redirect_stderr(io.StringIO()) as output:
            self.assertEqual(status.main(["--pack", str(pack), "--check-fresh"]), 2)
        self.assertIn(str(path), output.getvalue())

    def test_check_fresh_rejects_changed_evidence_without_head_change(self):
        pack = self.make_pack()
        (self.root / "journal.yaml").write_text("[]\n")

        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = status.main(["--pack", str(pack), "--check-fresh", "--json"])

        state = json.loads(out.getvalue())["pack"]
        self.assertEqual(code, 1)
        self.assertFalse(state["behind"])
        self.assertEqual(state["changed_inputs"], {"files": [str(self.root / "journal.yaml")]})

    def test_check_fresh_rejects_page_left_from_an_earlier_build(self):
        self.sign()
        self.write("pins.yaml", [PIN])
        pack = self.make_pack()
        path = pack / freshness.MANIFEST
        before = json.loads(path.read_text())
        before.pop("page")
        rounds.write_json(path, before)

        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = status.main(["--pack", str(pack), "--check-fresh", "--json"])

        self.assertEqual(code, 1)
        facts = json.loads(out.getvalue())
        self.assertEqual(facts["phase"], "verify")
        self.assertEqual(facts["pack"]["changed_inputs"], {"page": "нет готовой страницы для этих входов"})

    def test_check_fresh_rejects_missing_or_malformed_manifest_sections(self):
        pack = self.make_pack()
        path = pack / freshness.MANIFEST
        original = json.loads(path.read_text())
        for name, value in (("outputs", None), ("outputs", []), ("repositories", []), ("files", "bad"), ("options", [1]), ("page", [])):
            with self.subTest(name=name, value=value):
                modified = {**original, name: value}
                if value is None:
                    modified.pop(name)
                rounds.write_json(path, modified)

                with contextlib.redirect_stdout(io.StringIO()) as out:
                    code = status.main(["--pack", str(pack), "--check-fresh"])

                self.assertEqual(code, 1)
                self.assertIn(f"{freshness.MANIFEST}:", out.getvalue())
                self.assertIn(name, out.getvalue())

    def test_write_handoff_rejects_missing_output_hash_even_when_page_is_intact(self):
        pack = self.make_pack()
        path = pack / freshness.MANIFEST
        manifest = json.loads(path.read_text())
        manifest["outputs"].pop("test-coverage.json")
        rounds.write_json(path, manifest)
        (pack / "test-coverage.json").unlink()

        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = status.main(["--pack", str(pack), "--write-handoff", "--json"])

        facts = json.loads(out.getvalue())
        self.assertEqual(code, 1)
        self.assertIn("test-coverage.json", facts["pack"]["changed_inputs"]["manifest"])
        self.assertFalse((pack / status.HANDOFF).exists())

    def test_check_fresh_rejects_page_with_only_one_artifact_hash(self):
        pack = self.make_pack()
        path = pack / freshness.MANIFEST
        manifest = json.loads(path.read_text())
        manifest["page"].pop(str((pack / "data.json").resolve()))
        rounds.write_json(path, manifest)

        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = status.main(["--pack", str(pack), "--check-fresh", "--json"])

        self.assertEqual(code, 1)
        self.assertIn("data.json", json.loads(out.getvalue())["pack"]["changed_inputs"]["manifest"])

    def test_status_reports_malformed_pack_yaml_without_traceback(self):
        pack = self.make_pack()
        (pack / "pack.yaml").write_text("- запись вместо словаря\n")

        with contextlib.redirect_stderr(io.StringIO()) as error:
            code = status.main(["--pack", str(pack), "--check-fresh"])

        self.assertEqual(code, 2)
        self.assertIn("pack.yaml: ожидается словарь", error.getvalue())

    def test_status_reports_malformed_pack_or_claims_without_traceback(self):
        pack = self.make_pack()
        for name, payload in (("pack.json", [1]), ("claims.json", [1]), ("claims.json", {"items": [1]})):
            with self.subTest(name=name, payload=payload):
                path = pack / name
                before = path.read_bytes()
                rounds.write_json(path, payload)

                with contextlib.redirect_stderr(io.StringIO()) as error:
                    code = status.main(["--pack", str(pack), "--check-fresh"])

                self.assertEqual(code, 2)
                self.assertIn(f"{name}: ожидается", error.getvalue())
                path.write_bytes(before)

    def test_stale_handoff_is_visible_and_can_be_replaced_without_losing_historical_checks(self):
        pack = self.make_pack()
        self.write("assumptions.yaml", [{"id": "A-1-1", "title": "Файл в корне", "severity": "high",
                                          "verify": {"command": "test -f a.txt"}}])
        saved = yaml.safe_load((pack / "pack.yaml").read_text())
        self.capture_pack(pack, saved)
        path = pack / status.HANDOFF
        checks = {"round_76": {"status": "passed", "head": "prior", "tests": 42}}
        rounds.write_json(path, {"pack": {"head": "prior"}, "checks": checks})

        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = status.main(["--pack", str(pack), "--check-fresh", "--json"])
        self.assertEqual(code, 1)
        facts = json.loads(out.getvalue())
        self.assertEqual(facts["handoff"]["state"], "stale")
        self.assertIn("в сводке нет проверяемого отпечатка", status.report(facts))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(status.main(["--pack", str(pack), "--check-handoff"]), 1)

        self.status("--pack", str(pack), "--write-handoff", "--check-fresh")
        current = json.loads(path.read_text())
        self.assertEqual(current["checks"], checks)
        self.assertNotEqual(current["pack"]["head"], "prior")
        self.assertTrue(current["gate"]["verified"][0]["ok"])
        self.assertEqual(self.status("--pack", str(pack), "--check-handoff")["handoff"]["state"], "current")

        self.write("product-questions.yaml", [])
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = status.main(["--pack", str(pack), "--write-handoff", "--json"])
        self.assertEqual((code, json.loads(out.getvalue())["handoff"]["state"]), (1, "stale"))
        self.assertEqual(json.loads(path.read_text()), current)

    def test_handoff_integrity_allows_editing_historical_checks(self):
        pack = self.make_pack()
        self.status("--pack", str(pack), "--write-handoff")
        path = pack / status.HANDOFF
        saved = json.loads(path.read_text())
        rounds.write_json(path, {**saved, "checks": {"ci": "passed"}})
        self.assertEqual(self.status("--pack", str(pack), "--check-handoff")["handoff"]["state"], "current")

        rounds.write_json(path, {**saved, "phase": "ready"})

        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = status.main(["--pack", str(pack), "--check-handoff", "--json"])
        self.assertEqual((code, json.loads(out.getvalue())["handoff"]["state"]), (1, "stale"))

    def test_handoff_survives_listener_heartbeat_but_detects_changed_page_data(self):
        pack = self.make_pack()
        self.status("--pack", str(pack), "--write-handoff")
        rounds.write_json(pack / rounds.LISTENING, {"by": "agent", "ts": time.time()})
        self.assertEqual(self.status("--pack", str(pack), "--check-handoff")["handoff"]["state"], "current")
        (pack / "data.json").unlink()

        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = status.main(["--pack", str(pack), "--check-fresh", "--json"])

        self.assertEqual(code, 1)
        facts = json.loads(out.getvalue())
        self.assertEqual(facts["handoff"]["state"], "stale")
        self.assertIn("page", facts["pack"]["changed_inputs"])

    def test_check_handoff_rejects_new_round_on_same_inputs(self):
        pack = self.make_pack()
        self.status("--pack", str(pack), "--write-handoff")
        rounds.create_round(pack, [{"id": "S-1-1", "v": "ask", "note": "уточнить"}], self.git("rev-parse", "HEAD").strip())

        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = status.main(["--pack", str(pack), "--check-handoff", "--json"])

        self.assertEqual(code, 1)
        facts = json.loads(out.getvalue())
        self.assertEqual((facts["handoff"]["state"], facts["pack"]["changed_inputs"]), ("stale", {}))

    def test_pack_status_verifies_assumptions_in_its_own_repository(self):
        self.write("assumptions.yaml", [{"id": "A-1-1", "title": "Файл в корне", "severity": "high",
                                          "verify": {"command": "test -f a.txt"}}])
        pack = self.make_pack()

        facts = self.status("--pack", str(pack), "--verify")

        self.assertTrue(facts["gate"]["verified"][0]["ok"])

    def test_status_and_gate_share_the_last_failed_check_and_handoff_detects_the_next_run(self):
        marker = self.root / "bank-status"
        self.write("assumptions.yaml", [{"id": "A-1-1", "severity": "high", "status": "confirmed", "evidence": "bank",
                                          "verify": {"command": "test -f bank-status"}}])
        pack = self.make_pack()
        origin = self.status("--pack", str(pack), "--write-handoff")
        repeated = self.status("--pack", str(pack), "--verify", "--check-handoff")
        self.assertEqual(repeated["handoff"]["state"], "current")
        marker.touch()
        with mock.patch.object(gate, "run_check", side_effect=AssertionError("unexpected execution")):
            plain = self.status("--pack", str(pack), "--check-handoff")
            direct = gate.assess(self.spec)
        self.assertEqual(plain["gate"]["last_verified"], repeated["gate"]["verified"])
        self.assertNotEqual(origin["gate"]["verified"][0]["checked_at"], repeated["gate"]["verified"][0]["checked_at"])
        self.assertEqual(plain["gate"]["debt"]["assumptions_high"], direct["debt"]["assumptions_high"])
        self.assertEqual(plain["counts"]["assumptions"]["high_unconfirmed"], 1)
        self.assertIn("Последняя проверка A-1-1 не прошла", status.report(plain))
        self.assertTrue(gate.assess(self.spec, run_verify=True)["verified"][0]["ok"])
        self.assertEqual(self.status("--pack", str(pack))["handoff"]["state"], "stale")

    def test_pack_detects_extra_worktree_head_change_even_when_reference_is_pinned(self):
        extra = self.root.parent / f"{self.root.name}-extra"
        self.git("worktree", "add", "-qd", str(extra), "HEAD")
        self.addCleanup(self.git, "worktree", "remove", str(extra))
        pinned = self.git("rev-parse", "HEAD").strip()
        pack = self.make_pack()
        saved = yaml.safe_load((pack / "pack.yaml").read_text())
        saved["repo_extra"] = f"extra={extra}@{pinned}"
        (pack / "pack.yaml").write_text(yaml.safe_dump(saved))
        self.capture_pack(pack, saved)
        self.git("-C", str(extra), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "--allow-empty", "-qm", "next")

        state = self.status("--pack", str(pack))["pack"]

        self.assertFalse(state["behind"])
        self.assertEqual(state["changed_inputs"], {"repositories": ["extra"]})
        self.assertEqual(state["built_inputs"]["repositories"]["extra"]["revision"], pinned)

    def test_pack_detects_untracked_test_source_change(self):
        (self.root / "spec/config.yaml").write_text("test_index: scalatest\n")
        source = self.root / "RefundSpec.scala"
        source.write_text('class RefundSpec { "refund" in { assert(true) } }\n')
        pack = self.make_pack()
        source.write_text(source.read_text().replace("assert(true)", "assert(false)"))

        state = self.status("--pack", str(pack))["pack"]

        self.assertEqual(state["changed_inputs"], {"repositories": ["primary"]})

    def test_confirmed_product_answer_removes_debt_without_rewriting_signature(self):
        question = "нужен ли 409?"
        self.signed["D-1-1"].update(provisional=True, question=question)
        self.sign()
        original = (self.spec / "approvals.yaml").read_bytes()
        signature = {"hash": approvals.item_hash("decision", DECISIONS[0]), "chosen": "a"}
        self.write(approvals.PRODUCT_FILE, [{"id": "D-1-1", "status": "closed", "resolution": "confirmed",
                                             "question": question, "signature": signature}])
        pack = self.make_pack()

        facts = self.status("--pack", str(pack))

        self.assertEqual(facts["gate"]["debt"]["provisional"], [])
        self.assertEqual(facts["product_questions"][0]["status"], "closed")
        self.assertEqual((self.spec / "approvals.yaml").read_bytes(), original)

    def test_prior_answer_does_not_close_the_same_question_about_another_choice(self):
        question = "нужен ли такой ответ?"
        self.signed["D-1-1"].update(chosen="b", provisional=True, question=question)
        self.sign()
        records = [{"id": "D-1-1", "status": "closed", "resolution": "confirmed", "question": question,
                    "signature": {"hash": approvals.item_hash("decision", DECISIONS[0]), "chosen": "a"}}]
        self.write(approvals.PRODUCT_FILE, records)
        pack = self.make_pack()

        facts = self.status("--pack", str(pack))

        self.assertEqual(facts["product_questions"][0]["status"], "open")
        self.assertEqual([item["id"] for item in facts["gate"]["debt"]["provisional"]], ["D-1-1"])

    def test_open_blocking_fork_waits_for_owner(self):
        del self.signed["D-1-2"]
        self.sign()

        facts = self.status("--spec", str(self.spec))

        self.assertEqual(facts["phase"], "approve")
        self.assertEqual(facts["forks"], [{"id": "D-1-2", "title": "Блокирующая развилка", "raised": "implementation", "blocking": True, "implemented": None}])
        self.assertEqual(facts["next"], "ждёт владельца: D-1-2")

    def test_open_fork_of_small_task_pack_is_offered_for_chat(self):
        del self.signed["D-1-2"]
        self.sign()
        pack = self.make_pack()
        fork = DECISIONS[1]
        (pack / "decisions.json").write_text(json.dumps({"items": [
            {"id": fork["id"], "title": fork["title"], "decision": "что делать.", "queue": True, "section": "forks", "recommendation": "a",
             "options": [{"id": "a", "title": "так", "consequence": "одно"}, {"id": "b", "title": "иначе", "consequence": "другое"}],
             "hash": approvals.item_hash("decision", fork)}]}))
        self.capture_pack(pack, yaml.safe_load((pack / "pack.yaml").read_text()))

        facts = self.status("--pack", str(pack))

        self.assertEqual(facts["pack"]["chat"], {"allowed": True, "reason": "пунктов 1, порог 12", "count": 1, "tests": 0})
        self.assertEqual(facts["next"], f"ждёт владельца: D-1-2 — спроси в чате: `sayso chat questions --pack {pack}`")
        self.assertIn("Подпись в чате: можно — пунктов 1, порог 12", status.report(facts))

    def test_choice_other_than_implemented_is_a_rework(self):
        self.signed["D-1-1"]["chosen"] = "b"
        self.sign()
        self.write("pins.yaml", [])

        facts = self.status("--spec", str(self.spec))

        self.assertEqual((facts["phase"], facts["reworks"], facts["tests_locked"]), ("implement", ["D-1-1"], True))
        self.assertTrue(facts["next"].startswith("переделка по D-1-1, затем"))

    def test_high_scenario_without_test_signature_is_in_pin(self):
        self.sign()
        self.write("pins.yaml", [])

        facts = self.status("--spec", str(self.spec))

        self.assertEqual(facts["phase"], "pin")
        self.assertEqual((facts["pins"]["missing_ids"], facts["next"]), (["S-1-1"], "подпись тестов: S-1-1"))

    def test_change_without_debt_is_ready_to_merge(self):
        self.sign()
        self.write("pins.yaml", [PIN])

        facts = self.status("--spec", str(self.spec))

        self.assertEqual((facts["phase"], facts["gate"]["verdict"]), ("ready", "pass"))
        self.assertEqual(facts["next"], "готово к мержу")

    def test_status_preserves_gate_scope_and_legacy_waiver_reason(self):
        self.sign()
        self.write("waivers.yaml", [{"id": "S-1-1", "reason": "принимали без теста"}])

        facts = self.status("--spec", str(self.spec))

        self.assertEqual(facts["gate"], gate.assess(self.spec))
        self.assertEqual(facts["gate"]["scope"]["compare"]["status"], "not_provided")
        self.assertEqual(facts["gate"]["scope"]["verify"]["status"], "not_requested")
        self.assertEqual(facts["gate"]["scope"]["spec"]["sources"]["assumptions.yaml"]["status"], "absent")
        self.assertEqual(facts["gate"]["inactive_waivers"][0]["reason"], "принимали без теста")
        self.assertIn("прежняя причина: принимали без теста", status.report(facts))
        self.assertIn("compare (hidden): не передано — не проверялось", status.report(facts))

    def test_status_uses_category_bound_waiver_for_its_verdict(self):
        self.sign()
        target = gate.assess(self.spec)["debt"]["unpinned_high"][0]
        self.write("waivers.yaml", [{"id": target["id"], "category": "unpinned_high", "fingerprint": target["fingerprint"], "reason": "тест позже"}])

        facts = self.status("--spec", str(self.spec))

        self.assertEqual((facts["gate"]["verdict"], facts["gate"]["waived"][0]["category"]), ("concerns", "unpinned_high"))

    def test_abandoned_status_preserves_skipped_gate_scope(self):
        self.write("change.yaml", {"task": "KO-1", "abandoned": {"reason": "не нужна"}})

        facts = self.status("--spec", str(self.spec))

        self.assertTrue(facts["gate"]["abandoned"])
        self.assertTrue(all(check["status"] == "skipped_abandoned" for check in facts["gate"]["scope"].values()))
        self.assertIn("verify: пропущено: задача брошена", status.report(facts))

    def test_merged_task_without_capability_is_named_with_its_fallback(self):
        merged = self.root / "spec/changes/KO-9"
        merged.mkdir()
        (merged / "change.yaml").write_text("task: KO-9\n")
        (self.root / "spec/changes/KO-8").mkdir()
        (self.root / "spec/changes/KO-8/change.yaml").write_text("task: KO-8\ncapability: bar\n")

        facts = self.status("--spec", str(self.spec))

        self.assertEqual(facts["merged_without_capability"], [{"task": "KO-9", "capability": "ko-9"}])
        self.assertIn("Влитые задачи без capability в change.yaml, читаются под именем задачи: KO-9 → ko-9", status.report(facts))

    def test_merged_uncompressed_tasks_are_listed_without_changing_next_step(self):
        for name in ("KO-8", "KO-9"):
            (self.root / f"spec/changes/{name}").mkdir()
            (self.root / f"spec/changes/{name}/change.yaml").write_text(f"task: {name}\ncapability: bar\n")
        self.commit()
        (self.root / "spec/changes/KO-7").mkdir()
        (self.root / "spec/changes/KO-7/change.yaml").write_text("task: KO-7\ncapability: bar\n")

        facts = self.status("--spec", str(self.spec))

        self.assertEqual(facts["uncompressed"], ["KO-8", "KO-9"])
        self.assertEqual(facts["next"], status.next_step({key: value for key, value in facts.items() if key != "uncompressed"}))
        self.assertIn("Влитых задач, не сжатых в capability: 2 (KO-8, KO-9) — уборка отдельным коммитом на свежей основной ветке: "
                      "`sayso archive --merged`", status.report(facts))

    def test_test_signature_by_judge_is_counted_apart(self):
        self.sign()
        self.write("pins.yaml", [{**PIN, "chosen_via": "evidence", "judge": True}])

        facts = self.status("--spec", str(self.spec))

        self.assertEqual((facts["pins"]["signed"], facts["pins"]["judged"]), (1, 1))

    def test_pack_behind_worktree_head_asks_for_rebuild(self):
        self.sign()
        self.write("pins.yaml", [PIN])
        pack = self.make_pack()
        (self.root / "a.txt").write_text("b\n")
        head = self.commit()

        facts = self.status("--spec", str(self.spec), "--pack", str(pack))

        self.assertEqual((facts["pack"]["behind"], facts["pack"]["worktree_head"]), (True, head))
        self.assertEqual(facts["next"], f"пересобери: `sayso rebuild {pack}`")

    def test_pack_alone_takes_spec_from_pack_yaml(self):
        self.sign()
        pack = self.make_pack()

        facts = self.status("--pack", str(pack))

        self.assertEqual((facts["spec"], facts["pack"]["behind"], facts["pack"]["open_rounds"]), (str(self.spec), False, []))

    def test_pack_reports_unclaimed_rounds_listening_session_and_running_responder(self):
        self.sign()
        pack = self.make_pack()
        registry = self.root / "home" / "packs.json"
        self.enterContext(mock.patch.object(serve, "DEFAULT_REGISTRY", registry))
        for _ in range(2):
            rounds.create_round(pack, [{"id": "C-1"}], "abc", kind="question")
        rounds.claim_round(pack, 1, "KO-1")
        quiet = self.status("--pack", str(pack))["pack"]
        rounds.listen(pack, "KO-1", "2026-12-01T10:00:00+00:00", time.time())
        respond.take_lock(registry)
        self.addCleanup(respond.drop_lock, registry)

        heard = self.status("--pack", str(pack))["pack"]

        self.assertEqual((quiet["open_rounds"], quiet["unclaimed_rounds"], quiet["listening"], quiet["responder"]), ([1, 2], [2], False, False))
        self.assertEqual((heard["listening"], heard["responder"]), (True, True))

    def test_pack_reports_number_of_files_with_open_weakened_tests_and_explained_findings(self):
        self.sign()
        pack = self.make_pack()
        weakening = self.root / "weakening.json"
        explained = {"kind": "removed-test", "name": "x", "explained": {"by": "renamed", "why": "переименован"}}
        weakening.write_text(json.dumps({"items": [{"file": "a/ASpec.scala", "findings": [{"kind": "removed-file"}, explained]},
                                                   {"file": "a/BSpec.scala", "findings": []},
                                                   {"file": "a/CSpec.scala", "findings": [explained]}]}))
        saved = yaml.safe_load((pack / "pack.yaml").read_text())
        (pack / "pack.yaml").write_text(yaml.safe_dump({**saved, "weakening": str(weakening)}))

        facts = self.status("--pack", str(pack))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            status.main(["--pack", str(pack)])

        self.assertEqual((facts["pack"]["weakening"], facts["pack"]["weakening_explained"]), (1, 2))
        self.assertIn("Ослаблены тесты в файлах: 1 (объяснено автоматически находок: 2)", out.getvalue())

    def touch_capability_outside_touches(self):
        (self.root / "spec/orders").mkdir(parents=True)
        (self.root / "spec/orders/files.yaml").write_text("files: [a.txt]\n")
        self.write("change.yaml", {"task": "KO-1", "base": self.git("rev-parse", "HEAD").strip(), "touches": [{"refunds": "возврат не меняется"}]})
        (self.root / "a.txt").write_text("b\n")
        self.commit()
        self.sign()
        self.write("pins.yaml", [PIN])

    def test_pack_with_capability_file_outside_touches_asks_for_fork_before_owner_forks(self):
        self.touch_capability_outside_touches()
        pack = self.make_pack()

        facts = self.status("--pack", str(pack))

        self.assertEqual(facts["outside_touches"], ["orders"])
        self.assertEqual(facts["next"], "задета capability orders вне touches: открой развилку или добавь в touches")
        self.assertIn("Задеты capability вне touches: orders", status.report(facts))

    def test_bad_base_does_not_fail_status_and_is_reported_instead_of_outside_touches(self):
        self.touch_capability_outside_touches()
        self.write("change.yaml", {"task": "KO-1", "base": "nope", "touches": [{"refunds": "возврат не меняется"}]})
        pack = self.make_pack()

        facts = self.status("--pack", str(pack))

        self.assertNotIn("outside_touches", facts)
        self.assertIn("nope", facts["outside_touches_error"])
        self.assertEqual(facts["next"], "готово к мержу")
        self.assertIn(f"Задетые capability не посчитаны: {facts['outside_touches_error']}", status.report(facts))

    def test_spec_without_pack_has_no_outside_touches(self):
        self.touch_capability_outside_touches()

        facts = self.status("--spec", str(self.spec))

        self.assertNotIn("outside_touches", facts)
        self.assertEqual(facts["next"], "готово к мержу")

    def advance_main(self, name):
        self.git("checkout", "-q", "--detach", "origin/master")
        (self.root / name).write_text("main\n")
        self.git("update-ref", "refs/remotes/origin/master", self.commit())
        self.git("checkout", "-q", "-")

    def branch_from(self, base, ready=False):
        self.git("update-ref", "refs/remotes/origin/master", "HEAD")
        self.write("change.yaml", {"task": "KO-1", "base": base})
        if ready:
            self.sign()
            self.write("pins.yaml", [PIN])
        (self.root / "a.txt").write_text("branch\n")
        self.commit()

    def test_main_ahead_counts_commits_and_files_touched_by_both(self):
        self.branch_from(self.git("rev-parse", "HEAD").strip())
        self.advance_main("a.txt")
        self.advance_main("c.txt")

        facts = self.status("--pack", str(self.make_pack()))

        self.assertEqual({key: facts["base"][key] for key in ("main", "main_ahead", "overlap", "moved")},
                         {"main": "origin/master", "main_ahead": 2, "overlap": 1, "moved": False})
        self.assertIn("origin/master впереди, коммитов: 2, файлов ветки задето: 1", status.report(facts))

    def test_stacked_branch_with_base_outside_main_is_not_moved(self):
        self.git("update-ref", "refs/remotes/origin/master", "HEAD")
        (self.root / "b.txt").write_text("чужая ветка\n")
        stack = self.commit()
        self.write("change.yaml", {"task": "KO-1", "base": stack})
        (self.root / "a.txt").write_text("branch\n")
        self.commit()

        facts = self.status("--pack", str(self.make_pack()))

        self.assertEqual((facts["base"]["moved"], facts["base"]["main_ahead"]), (False, 0))

    def test_rebased_branch_with_old_base_asks_to_update_base(self):
        self.branch_from(self.git("rev-parse", "HEAD").strip(), ready=True)
        self.advance_main("c.txt")
        self.git("-c", "user.name=t", "-c", "user.email=t@t", "rebase", "-q", "origin/master")

        facts = self.status("--pack", str(self.make_pack()))

        self.assertEqual((facts["base"]["moved"], facts["base"]["main_ahead"]), (True, 0))
        self.assertEqual(facts["next"], "ветка перенесена, base в change.yaml старый: обнови base и прогони `sayso rebase-check`")

    def test_ready_change_with_main_ahead_asks_to_rebase_before_merge(self):
        self.branch_from(self.git("rev-parse", "HEAD").strip(), ready=True)
        self.advance_main("a.txt")

        facts = self.status("--pack", str(self.make_pack()))

        self.assertEqual((facts["phase"], facts["next"]),
                         ("ready", "основная ветка ушла вперёд (коммитов: 1, файлов ветки задето: 1): перенеси ветку, см. «Ребейз» в spec-format.md"))

    def test_repo_without_main_branch_has_no_base_facts(self):
        self.branch_from(self.git("rev-parse", "HEAD").strip())
        self.git("update-ref", "-d", "refs/remotes/origin/master")

        facts = self.status("--pack", str(self.make_pack()))

        self.assertNotIn("base", facts)
        self.assertNotIn("base_error", facts)

    def test_bad_base_does_not_fail_status_and_is_reported_as_base_error(self):
        self.branch_from("nope")

        facts = self.status("--pack", str(self.make_pack()))

        self.assertNotIn("base", facts)
        self.assertIn("nope", facts["base_error"])
        self.assertIn(f"Отставание от основной ветки не посчитано: {facts['base_error']}", status.report(facts))

    def test_light_mode_is_in_facts_and_first_line(self):
        self.write("change.yaml", {"task": "KO-1", "mode": "light"})

        facts = self.status("--spec", str(self.spec))

        self.assertEqual(facts["mode"], "light")
        self.assertEqual(status.report(facts).splitlines()[0], "KO-1 · light · intake")

    def test_abandoned_change_has_its_phase_line_and_next_step_and_pack_is_not_behind(self):
        self.write("change.yaml", {"task": "KO-1", "abandoned": {"at": "2026-11-06", "by": "kirill", "reason": "задача закрыта продуктом"}})
        pack = self.make_pack()
        (self.root / "a.txt").write_text("b\n")
        self.commit()

        facts = self.status("--pack", str(pack))

        self.assertEqual((facts["phase"], facts["next"]), ("abandoned", "удали папку изменения или сними abandoned"))
        self.assertEqual((facts["gate"]["verdict"], facts["pack"]["behind"], facts["pack"]["stale_items"]), ("pass", False, []))
        self.assertEqual(status.report(facts).splitlines()[:2], ["KO-1 · full · abandoned", "Брошено 2026-11-06, kirill: задача закрыта продуктом"])

    def queue_tests(self, pack):
        pin = lambda scenario, **proof: {"id": f"pin:{scenario}", "scenario": scenario, "pin": {}, "section": "tests", "risk": "high",
                                         "evidence_of": {"mutation": "none", "judge": None, **proof}}
        (pack / "claims.json").write_text(json.dumps({"items": [
            pin("S-1-1", mutation="pending"), pin("S-1-2"), pin("S-1-3", mutation="killed"), pin("S-1-4", judge="protects"),
            {**pin("S-1-5", mutation="pending"), "readonly": True}, {**pin("S-1-6", mutation="pending"), "risk": "medium"}]}))

    def test_pack_names_high_tests_queued_without_mutation_run_or_judge(self):
        pack = self.make_pack()
        self.queue_tests(pack)

        facts = self.status("--pack", str(pack))

        self.assertEqual(facts["pack"]["unproven"], {"mutations": ["S-1-1"], "judge": ["S-1-2"]})
        self.assertIn("Тесты high в очереди без доказательства: мутации не прогонялись — 1, нет ни мутации, ни судьи — 1", status.report(facts))

    def test_answered_implement_round_fails_until_queued_high_tests_are_proven(self):
        pack = self.make_pack()
        self.queue_tests(pack)
        work = rounds.create_round(pack, [], "abc", kind="implement")
        rounds.write_json(rounds.rounds_dir(pack) / f"{work}-response.json", {"round": work, "status": "fixed", "items": [], "note": "сделано"})

        answer = self.status("--pack", str(pack))["pack"]["last_answer"]

        self.assertEqual((answer["round"], [problem.split(" — ")[0] for problem in answer["problems"]]),
                         (work, ["мутации не прогонялись (1): S-1-1", "нет ни мутации, ни судьи (1): S-1-2"]))

    def answer_work(self, pack):
        work = rounds.create_round(pack, [], "abc", kind="implement")
        rounds.write_json(rounds.rounds_dir(pack) / f"{work}-response.json", {"round": work, "status": "fixed", "items": [], "note": "сделано"})

    def test_answered_implement_round_fails_while_owner_verdicts_are_not_approved(self):
        pack = self.make_pack()
        scenario = SCENARIOS[0]
        (pack / "claims.json").write_text(json.dumps({"items": [{"id": scenario["id"], "hash": approvals.item_hash("scenario", scenario)}]}))
        rounds.write_json(pack / "verdicts.json", {scenario["id"]: {"v": "ok", "choice": "ok"}})
        self.answer_work(pack)

        before = self.status("--pack", str(pack))["pack"]["last_answer"]["problems"]
        with contextlib.redirect_stdout(io.StringIO()):
            approvals.main(["--pack", str(pack), "--draft", str(self.spec), "--by", "anna"])
        after = self.status("--pack", str(pack))["pack"]["last_answer"]["problems"]

        self.assertEqual(([problem.split(" — ")[0] for problem in before], after), ([f"подписи владельца не перенесены (1): {scenario['id']}"], []))

    def test_answered_question_round_does_not_demand_mutations(self):
        pack = self.make_pack()
        self.queue_tests(pack)
        asked = rounds.create_round(pack, [{"id": "task:1"}], "abc", kind="question")
        rounds.write_json(rounds.rounds_dir(pack) / f"{asked}-response.json", {"round": asked, "items": [{"id": "task:1", "status": "answered", "text": "Да"}]})

        self.assertEqual(self.status("--pack", str(pack))["pack"]["last_answer"], {"round": asked, "problems": []})

    def test_abandoned_flag_without_details_still_counts_as_abandoned(self):
        self.write("change.yaml", {"task": "KO-1", "abandoned": True})

        facts = self.status("--spec", str(self.spec))

        self.assertEqual((facts["phase"], facts["abandoned"]), ("abandoned", {"at": "", "by": "", "reason": ""}))
        self.assertEqual(status.report(facts).splitlines()[1], "Брошено")

    def test_validate_check_json_gives_errors_and_warnings(self):
        inputs = self.root / "empty"
        inputs.mkdir()

        with contextlib.chdir(self.root), contextlib.redirect_stdout(io.StringIO()) as out:
            code = validate.main(["check", "--inputs", str(inputs), "--draft", "--json"])

        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out.getvalue()), {"errors": [{"where": "tour.json", "message": "файла нет"},
                                                                 {"where": "claims.json", "message": "файла нет"}], "warnings": []})


if __name__ == "__main__":
    unittest.main()
