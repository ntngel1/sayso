import argparse
from datetime import datetime
from pathlib import Path
import sys

import yaml

from sayso import approvals, pin_pack, rounds

PINS_FILE = "pins.yaml"


def pin_signature(card, test, scenario_id, verdict):
    note = approvals.fresh_note(verdict)
    evidence = verdict.get("choice") == "evidence"
    return {"scenario": scenario_id, "test": pin_pack.test_key(test), **({"repo": test["repo"]} if test.get("repo") else {}),
            "body_hash": test["body_hash"], "verdict": "approved" if verdict["v"] == "ok" else "rejected", **({"note": note} if note else {}),
            **({"chosen_via": "evidence"} if evidence else {}),
            **({"judge": True} if evidence and card.get("evidence_of", {}).get("judge") == "protects" else {})}


def build(pack, spec, journal, by, previous=(), now=None, prefix=""):
    """Подписи «тест про это» по оценкам консоли: запись на тест сценария с хэшем тела, которое видел владелец.
    Сценарий или тесты, изменившиеся после сборки пакета, не подписываются. `prefix` — приставка id pin-пунктов пакета задачи."""
    pack = Path(pack)
    verdicts = {key[len(prefix):]: value for key, value in (rounds.read_complete_json(pack / "verdicts.json") or {}).items() if key.startswith(prefix)}
    packed = {item["id"][len(prefix):]: item for item in (rounds.read_complete_json(pack / "claims.json") or {}).get("items", [])
              if item["id"].startswith(prefix) and "pin" in item}
    scenarios = {item["id"]: item for item in spec["scenario"]}
    previous = {(entry.get("scenario"), *pin_pack.test_key(entry.get("test") or {}).values()): entry for entry in previous or []}
    at = (now or datetime.now()).strftime("%Y-%m-%dT%H:%M")
    entries, skipped = [], []
    for record in pin_pack.merge_journal(journal):
        scenario_id = record.get("scenario")
        verdict = verdicts.get(scenario_id)
        if not verdict or packed.get(scenario_id, {}).get("readonly"):
            continue
        claim, scenario = packed.get(scenario_id), scenarios.get(scenario_id)
        if claim is None or scenario is None:
            skipped.append(f"{scenario_id}: сценария нет в {'пакете' if claim is None else 'спеке'}")
            continue
        if claim.get("hash") != approvals.item_hash("scenario", scenario):
            skipped.append(f"{scenario_id}: текст сценария изменился после сборки пакета, пересобери пакет")
            continue
        tests = claim["pin"]["tests"]
        if [pin_pack.test_key(test) for test in record.get("tests") or []] != [pin_pack.test_key(test) for test in tests]:
            skipped.append(f"{scenario_id}: тесты в журнале изменились после сборки пакета, пересобери пакет")
            continue
        if approvals.awaits_resign("scenario", verdict) or verdict.get("v") not in ("ok", "bad"):
            continue
        if approvals.verdict_state(verdict, claim) == "stale":
            skipped.append(f"{scenario_id}: оценка дана по прежнему тексту теста — подпиши заново на странице")
            continue
        note = approvals.fresh_note(verdict)
        if verdict["v"] == "bad" and not note:
            skipped.append(f"{scenario_id}: «не про это» без комментария — опиши, что не так с тестом")
            continue
        if not all(test["found"] for test in tests):
            skipped.append(f"{scenario_id}: тело теста не найдено в worktree, подписывать нечего")
            continue
        if any(test.get("truncated") or not test.get("body_hash") for test in tests):
            skipped.append(f"{scenario_id}: полное тело теста не определено, подпись недоступна")
            continue
        for test in tests:
            key = pin_pack.test_key(test)
            entry = {**pin_signature(claim, test, scenario_id, verdict), "by": by, "at": at}
            old = previous.get((scenario_id, *key.values()))
            if old and {**old, "at": at} == entry:
                entry["at"] = old["at"]
            entries.append(entry)
    return entries, skipped


def merge(previous, entries, journal):
    """Подписи сценариев, оценённых в пакете, заменяются целиком; остальные остаются. Порядок — порядок журнала."""
    signed = {entry["scenario"] for entry in entries}
    kept = [entry for entry in previous or [] if entry.get("scenario") not in signed]
    order = list(dict.fromkeys([*[record.get("scenario") for record in journal], *[entry.get("scenario") for entry in kept]]))
    by_scenario = {}
    for entry in [*kept, *entries]:
        by_scenario.setdefault(entry.get("scenario"), []).append(entry)
    return [entry for scenario_id in order for entry in by_scenario.get(scenario_id, [])]


def summary(entries, spec, journal, out):
    approved = sum(1 for entry in entries if entry["verdict"] == "approved")
    print(f"Подписей тестов: {len(entries)}, из них «про это»: {approved}, «не про это»: {len(entries) - approved}; файл {out}")
    scenarios = {entry["scenario"] for entry in entries}
    by_evidence = {entry["scenario"] for entry in entries if entry.get("chosen_via") == "evidence"}
    by_judge = {entry["scenario"] for entry in entries if entry.get("judge")}
    print(f"Сценариев с подписью тестов: по доказательствам {len(by_evidence)}{f' (из них по судье {len(by_judge)})' if by_judge else ''}, "
          f"глазами {len(scenarios - by_evidence)}")
    risks = {item["id"]: item.get("risk") for item in spec["scenario"]}
    signed = {entry["scenario"] for entry in entries}
    unsigned = [record["scenario"] for record in pin_pack.merge_journal(journal) if risks.get(record["scenario"]) == "high" and record["scenario"] not in signed]
    print(f"High без подписи ({len(unsigned)}): {', '.join(unsigned) or 'нет'}")


def approve_task(pack, spec_dir, journal_path, by, prefix):
    out = Path(spec_dir) / PINS_FILE
    previous = (yaml.safe_load(out.read_text()) or []) if out.exists() else []
    spec = approvals.load_draft(spec_dir)
    journal = pin_pack.task_journal(spec, journal_path)
    entries, skipped = build(pack, spec, journal, by, previous, prefix=prefix)
    entries = merge(previous, entries, journal)
    entries, removed = prune(entries, journal) if journal_path else (entries, [])
    entries = mark_stale(entries, current_bodies(pack, prefix))
    out.write_text(yaml.safe_dump(entries, allow_unicode=True, sort_keys=False, width=1000) if entries else "[]\n")
    for line in skipped:
        print(f"Пропущено: {line}")
    if removed:
        print(f"Удалены подписи несуществующих тестов ({len(removed)}): "
              + "; ".join(f"{entry.get('scenario')} {(entry.get('test') or {}).get('suite')} {(entry.get('test') or {}).get('name')}" for entry in removed))
    stale = [entry for entry in entries if entry.get("stale")]
    if stale:
        print(f"Подписи тестов устарели, тело изменилось ({len(stale)}): "
              + "; ".join(f"{entry.get('scenario')} {(entry.get('test') or {}).get('name')}" for entry in stale))
    summary(entries, spec, journal, out)
    filled = fill_tests(Path(spec_dir) / "scenarios.yaml", approved_tests(entries, (spec["change"].get("repos") or [None])[0]))
    if filled:
        print(f"Тесты записаны в scenarios.yaml ({len(filled)}): {', '.join(filled)}")


def current_bodies(pack, prefix):
    """Хэши тел тестов, по которым собран пакет: {(сценарий, модуль, сьют, имя): body_hash}."""
    bodies = {}
    for item in (rounds.read_complete_json(Path(pack) / "claims.json") or {}).get("items", []):
        if item["id"].startswith(prefix) and "pin" in item:
            for test in item["pin"]["tests"]:
                if test.get("found"):
                    bodies[(item["scenario"], *pin_pack.test_key(test).values())] = None if test.get("truncated") else test.get("body_hash")
    return bodies


def mark_stale_file(pack, spec_dir):
    """Помечает в pins.yaml подписи тестов, чьё тело в пакете изменилось; новых подписей не ставит. Возвращает, сколько пометил."""
    path = Path(spec_dir) / PINS_FILE
    if not path.exists():
        return 0
    entries = yaml.safe_load(path.read_text()) or []
    marked = mark_stale(entries, current_bodies(pack, approvals.PIN_PREFIX))
    added = sum(1 for entry in marked if entry.get("stale")) - sum(1 for entry in entries if entry.get("stale"))
    if marked != entries:
        path.write_text(yaml.safe_dump(marked, allow_unicode=True, sort_keys=False, width=1000))
    return added


def mark_stale(entries, bodies):
    """Подпись, чей тест изменился после неё, остаётся для истории с `stale: true`; тело вернулось — подпись снова действует.
    Тест, которого нет в пакете, не трогаем: сверить не с чем."""
    marked = []
    for entry in entries:
        key = (entry.get("scenario"), *pin_pack.test_key(entry.get("test") or {}).values())
        if key not in bodies:
            marked.append(entry)
            continue
        rest = {key: value for key, value in entry.items() if key != "stale"}
        marked.append({**rest, "stale": True} if bodies[key] != entry.get("body_hash") else rest)
    return marked


def approved_tests(entries, repo):
    """Тесты сценариев из действующих подписей «про это»: {сценарий: [{repo, module, suite, name}]}."""
    tests = {}
    for entry in entries:
        if entry.get("verdict") != "approved" or entry.get("stale"):
            continue
        where = entry.get("repo") or repo
        tests.setdefault(entry["scenario"], []).append({**({"repo": where} if where else {}), **pin_pack.test_key(entry.get("test") or {})})
    return tests


def same_test(old, new):
    if isinstance(old, dict):
        return (pin_pack.test_key(old) == pin_pack.test_key(new)
                and (not old.get("repo") or not new.get("repo") or old["repo"] == new["repo"]))
    return not new.get("suite") and str(old) == new["name"]


def flow_line(test):
    return yaml.safe_dump([test], default_flow_style=True, allow_unicode=True, sort_keys=False, width=10 ** 6).strip()[1:-1]


def following_line(text, node):
    end = node.end_mark
    if isinstance(node, (yaml.MappingNode, yaml.SequenceNode)) and not node.flow_style or not end.column:
        return end.index - end.column
    line_end = text.find("\n", end.index)
    return len(text) if line_end < 0 else line_end + 1


def fill_tests(path, tests):
    """Дописывает ссылки в YAML, сохраняя текст прежних записей и комментарии."""
    if not path.exists() or not tests:
        return []
    text = path.read_text()
    existing = yaml.safe_load(text) or []
    tree = yaml.compose(text)
    edits, filled = [], []
    for scenario, node in zip(existing, tree.value if tree else []):
        scenario_id = scenario.get("id")
        known = list(scenario.get("tests") or [])
        added = []
        for test in tests.get(scenario_id, []):
            if not any(same_test(old, test) for old in [*known, *added]):
                added.append(test)
        if not added:
            continue
        key, value = next(((key, value) for key, value in node.value if key.value == "tests"), (None, None))
        if node.flow_style and key is None:
            start = node.end_mark.index - 1
            edits.append((start, start, ", tests: [" + ", ".join(map(flow_line, added)) + "]"))
        elif isinstance(value, yaml.SequenceNode) and value.flow_style and (value.value or node.flow_style):
            start = value.end_mark.index - 1
            separator = ", " if value.value and not text[value.value[-1].end_mark.index:start].lstrip().startswith(",") else ""
            edits.append((start, start, separator + ", ".join(map(flow_line, added))))
        elif isinstance(value, yaml.SequenceNode) and value.value:
            start = following_line(text, value.value[-1])
            indent = " " * value.start_mark.column
            edits.append((start, start, appended_tests(text, start, indent, added)))
        elif key is not None:
            if not isinstance(value, (yaml.SequenceNode, yaml.ScalarNode)) or value.value not in ([], "", "null", "~"):
                raise ValueError(f"{path}:{scenario_id}: tests — нужен список ссылок")
            indent = " " * (key.start_mark.column + 2)
            start = following_line(text, value)
            value_start = key.end_mark.index + 1
            edits.extend(((value_start, value.end_mark.index, ""), (start, start, appended_tests(text, start, indent, added))))
        else:
            start = following_line(text, node.value[-1][1])
            indent = " " * node.start_mark.column
            prefix = "\n" if start and text[start - 1] != "\n" else ""
            edits.append((start, start, prefix + indent + "tests:\n" + appended_tests("\n", 1, indent + "  ", added)))
        filled.append(scenario_id)
    if filled:
        for start, end, replacement in sorted(edits, reverse=True):
            text = text[:start] + replacement + text[end:]
        yaml.safe_load(text)
        path.write_text(text)
    return filled


def appended_tests(text, start, indent, tests):
    prefix = "\n" if start and text[start - 1] != "\n" else ""
    return prefix + "".join(f"{indent}- {flow_line(test)}\n" for test in tests)


def prune(entries, journal):
    """Подписи тестов, которых нет ни в одной записи журнала (пара сьют и имя): тест переименован или удалён."""
    known = {(test.get("suite"), test.get("name")) for record in journal for test in record.get("tests") or []}
    kept = [entry for entry in entries if ((entry.get("test") or {}).get("suite"), (entry.get("test") or {}).get("name")) in known]
    return kept, [entry for entry in entries if entry not in kept]


def check(report, claims, pins_path):
    """Подпись теста с хэшем другого тела — ошибка, пока approve не пометил её `stale`; у сценария high без подписи
    теста — предупреждение. Без pins.yaml проверки нет: фаза Pin не началась."""
    if not pins_path.exists():
        return
    pins = {(entry.get("scenario"), *pin_pack.test_key(entry.get("test") or {}).values()): entry
            for entry in yaml.safe_load(pins_path.read_text()) or []}
    for claim in claims:
        for test in (claim.get("pin") or {}).get("tests", []):
            where, named = f"claims.json:{claim.get('id')}", f"{test.get('suite')} «{test.get('name')}»"
            entry = pins.get((claim.get("scenario", claim.get("id")), *pin_pack.test_key(test).values()))
            if entry is None:
                if claim.get("risk") == "high":
                    report.warn(where, f"нет подписи «тест про это» в {PINS_FILE} для {named}")
            elif not test.get("body_hash"):
                report.warn(where, f"полное тело {named} не определено, подпись не сверить")
            elif entry.get("body_hash") != test["body_hash"] and entry.get("stale"):
                report.warn(where, f"тело {named} изменилось после подписи, подпись устарела")
            elif entry.get("body_hash") != test["body_hash"]:
                report.error(where, f"тело {named} изменилось после подписи, а подпись не помечена stale: запусти sayso approve")
            elif entry.get("verdict") == "rejected" and claim.get("risk") == "high":
                report.warn(where, f"владелец отклонил {named}: {entry.get('note', '')}")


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
    summary(entries, spec, journal, out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
