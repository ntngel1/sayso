import argparse
from datetime import datetime
from pathlib import Path
import sys

import yaml

from mandate import approvals, pin_pack, rounds

PINS_FILE = "pins.yaml"


def build(pack, spec, journal, by, previous=(), now=None):
    """Подписи «тест про это» по оценкам консоли: запись на тест сценария с хэшем тела, которое видел владелец.
    Сценарий или тесты, изменившиеся после сборки пакета, не подписываются."""
    pack = Path(pack)
    verdicts = rounds.read_complete_json(pack / "verdicts.json") or {}
    packed = {item["id"]: item for item in (rounds.read_complete_json(pack / "claims.json") or {}).get("items", [])}
    scenarios = {item["id"]: item for item in spec["scenario"]}
    previous = {(entry.get("scenario"), *pin_pack.test_key(entry.get("test") or {}).values()): entry for entry in previous or []}
    at = (now or datetime.now()).strftime("%Y-%m-%dT%H:%M")
    entries, skipped = [], []
    for record in journal:
        scenario_id = record.get("scenario")
        verdict = verdicts.get(scenario_id)
        if not verdict:
            continue
        claim, scenario = packed.get(scenario_id), scenarios.get(scenario_id)
        if claim is None or scenario is None:
            skipped.append(f"{scenario_id}: сценария нет в {'пакете' if claim is None else 'спеке'}")
            continue
        if claim.get("hash") != approvals.item_hash("scenario", scenario):
            skipped.append(f"{scenario_id}: текст сценария изменился после сборки пакета, пересобери pin-pack")
            continue
        tests = claim["pin"]["tests"]
        if [pin_pack.test_key(test) for test in record.get("tests") or []] != [pin_pack.test_key(test) for test in tests]:
            skipped.append(f"{scenario_id}: тесты в журнале изменились после сборки пакета, пересобери pin-pack")
            continue
        if approvals.awaits_resign("scenario", verdict) or verdict.get("v") not in ("ok", "bad"):
            continue
        note = approvals.fresh_note(verdict)
        if verdict["v"] == "bad" and not note:
            skipped.append(f"{scenario_id}: «не про это» без комментария — опиши, что не так с тестом")
            continue
        if not all(test["found"] for test in tests):
            skipped.append(f"{scenario_id}: тело теста не найдено в worktree, подписывать нечего")
            continue
        for test in tests:
            key = pin_pack.test_key(test)
            entry = {"scenario": scenario_id, "test": key, "body_hash": test["body_hash"], "by": by, "at": at,
                     "verdict": "approved" if verdict["v"] == "ok" else "rejected", **({"note": note} if note else {})}
            old = previous.get((scenario_id, *key.values()))
            if old and {**old, "at": at} == entry:
                entry["at"] = old["at"]
            entries.append(entry)
    return entries, skipped


def check(report, claims, pins_path):
    """У сценария high с тестом — подпись на каждый тест с хэшем текущего тела. Без pins.yaml проверки нет: фаза Pin не началась."""
    if not pins_path.exists():
        return
    pins = {(entry.get("scenario"), *pin_pack.test_key(entry.get("test") or {}).values()): entry
            for entry in yaml.safe_load(pins_path.read_text()) or []}
    for claim in claims:
        if claim.get("risk") != "high":
            continue
        for test in (claim.get("pin") or {}).get("tests", []):
            where = f"claims.json:{claim.get('id')}"
            entry = pins.get((claim.get("id"), *pin_pack.test_key(test).values()))
            if entry is None:
                report.warn(where, f"нет подписи «тест про это» в {PINS_FILE} для {test.get('suite')} «{test.get('name')}»")
            elif entry.get("body_hash") != test.get("body_hash"):
                report.warn(where, f"тело {test.get('suite')} «{test.get('name')}» изменилось после подписи")
            elif entry.get("verdict") == "rejected":
                report.warn(where, f"владелец отклонил {test.get('suite')} «{test.get('name')}»: {entry.get('note', '')}")


def main(argv=None, prog=None):
    parser = argparse.ArgumentParser(prog=prog, description="Подписи «тест про это» по оценкам консоли: pins.yaml спеки изменения")
    parser.add_argument("--pack", required=True, help="каталог пакета pin-pack с verdicts.json")
    parser.add_argument("--spec", required=True, help="каталог спеки изменения spec/changes/KO-<n>")
    parser.add_argument("--journal", required=True, help="журнал исполнителя journal.yaml")
    parser.add_argument("--by", required=True, help="кто подписывает")
    args = parser.parse_args(argv)
    out = Path(args.spec) / PINS_FILE
    previous = yaml.safe_load(out.read_text()) if out.exists() else []
    spec = approvals.load_draft(args.spec)
    journal = pin_pack.load_journal(args.journal)
    entries, skipped = build(args.pack, spec, journal, args.by, previous)
    out.write_text(yaml.safe_dump(entries, allow_unicode=True, sort_keys=False, width=1000) if entries else "[]\n")
    for line in skipped:
        print(f"Пропущено: {line}")
    approved = sum(1 for entry in entries if entry["verdict"] == "approved")
    print(f"Подписей тестов: {len(entries)}, из них «про это»: {approved}, «не про это»: {len(entries) - approved}; файл {out}")
    risks = {item["id"]: item.get("risk") for item in spec["scenario"]}
    signed = {entry["scenario"] for entry in entries}
    unsigned = [record.get("scenario") for record in journal if risks.get(record.get("scenario")) == "high" and record.get("scenario") not in signed]
    print(f"High без подписи ({len(unsigned)}): {', '.join(unsigned) or 'нет'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
