import argparse
from datetime import datetime
import hashlib
from pathlib import Path
import re
import sys

import yaml

from sayso import rounds

DRAFT_FILES = {"scenario": "scenarios.yaml", "decision": "decisions.yaml", "assumption": "assumptions.yaml"}
PACK_FILES = {"scenario": "claims.json", "decision": "decisions.json", "assumption": "assumptions.json"}
HASH_LENGTH = 12
PIN_PREFIX = "pin:"
VERIFY_PREFIX = "verify:"
VERIFY_FILE = "verify-verdicts.yaml"
PRODUCT_PREFIX = "product:"
TASK_PREFIX = "task:"
SCOPE_PREFIX = "scope:"
PRODUCT_FILE = "product-questions.yaml"
PRODUCT_PACK = "product.json"
TASK_FILE = "task.json"
SCENARIO_ID = re.compile(r"\bS-\d+-R?\d+\b")
RISK_CHOICE = "risk"
MOCK_SOURCES = ("тест-заглушка", "заглушка", "mock", "stub")
CONTRACT_SOURCES = {"docs": ("документ", "docs", "documentation"), "ask-vendor": ("вендор", "ответ вендора", "vendor", "vendor-response"),
                    "code": ("код", "комментарий в коде", "code", *MOCK_SOURCES)}


def flat(value):
    return " ".join(str(value or "").split())


def retired_of(item):
    """moved_to строкой агенты пишут вместо списка: в пакет и в хэш оно идёт списком, черновая проверка это отвергает."""
    retired = item.get("retired")
    if not isinstance(retired, dict):
        return None
    moved = retired.get("moved_to")
    return {**retired, "moved_to": [moved] if moved else []} if isinstance(moved, str) else retired


def retired_text(item):
    """Снятие входит в хэш, только когда оно есть: подпись снятия не совпадает с подписью текста, а хэши остальных пунктов прежние."""
    retired = retired_of(item)
    if retired is None:
        return []
    return [f"retired: {flat(retired.get('by'))} -> {', '.join(flat(target) for target in retired.get('moved_to') or [])}"]


def canonical_text(kind, item):
    if kind == "scenario":
        parts = [*[item.get(field) for field in ("title", "given", "when", "then", "kind")], *retired_text(item)]
    elif kind == "decision":
        parts = [item.get("title"), item.get("question"),
                 *[f"{option.get('id')}: {flat(option.get('text'))} | {flat(option.get('consequence'))}" for option in item.get("options") or []]]
    else:
        parts = [item.get("title"), item.get("assumption"), *retired_text(item)]
    return "\n".join(flat(part) for part in parts)


def item_hash(kind, item):
    return hashlib.sha256(canonical_text(kind, item).encode()).hexdigest()[:HASH_LENGTH]


def current_signature(signed, kind, item):
    """Действующая подпись: запись approvals.yaml, чей хэш совпадает с текущим текстом пункта."""
    entry = signed.get(item.get("id"))
    return entry if entry and entry.get("hash") == item_hash(kind, item) else None


def observation_problem(assumption):
    if assumption.get("status") != "confirmed":
        return ""
    method = assumption.get("verify_by")
    plan = assumption.get("verification_plan")
    source = flat(assumption.get("source")).casefold()
    contract = isinstance(plan, dict) and plan.get("kind") == "contract"
    if source in ("нет", "none"):
        return "не указан источник подтверждения"
    if source in MOCK_SOURCES and not (method == "code" and (contract or plan is None)):
        return "проверка на заглушке не подтверждает поведение внешней системы"
    if contract and source not in CONTRACT_SOURCES.get(flat(method), ()):
        return "для подтверждения контракта нужен источник, соответствующий verify_by"
    if contract or (plan is None and method not in ("probe-stage", "deploy", "accept-risk") and source != "живая проверка"):
        evidence = assumption.get("evidence")
        if not isinstance(evidence, str) or not evidence.strip():
            return "не указано свидетельство в evidence"
        return ""
    probe = assumption.get("probe")
    probe = probe if isinstance(probe, dict) else {}
    for field in ("environment", "result", "artifact"):
        if not isinstance(probe.get(field), str) or not probe[field].strip():
            return f"для подтверждения требуется probe.{field}"
    expected = plan.get("environment") if isinstance(plan, dict) else None
    if expected and flat(expected).casefold() != flat(probe["environment"]).casefold():
        return "среда наблюдения отличается от среды в плане проверки"
    return ""


def assumption_outcome(assumption, entry=None):
    status = assumption.get("status")
    if status == "contradicted":
        return "contradicted"
    if status == "confirmed" and not observation_problem(assumption):
        return "confirmed"
    entry = entry or {}
    if entry.get("verdict") == "approved" and entry.get("accept_risk") is True:
        return "accepted_risk"
    if entry.get("verdict") == "rejected":
        return "rejected"
    return "unverified"


def assumption_debt(assumption, entry):
    return assumption.get("severity") == "high" and assumption_outcome(assumption, entry) in ("unverified", "contradicted")


def exclusive_pairs(scenarios):
    """`exclusive_with` симметричен: пара, названная одной стороной, действует для обеих."""
    pairs = {scenario["id"]: list(scenario.get("exclusive_with") or []) for scenario in scenarios}
    for scenario_id, others in list(pairs.items()):
        for other in others:
            if scenario_id not in pairs.setdefault(other, []):
                pairs[other].append(scenario_id)
    return pairs


def branch_states(spec, signed, exclusive):
    """Сценарии чужой ветви: развилка из `requires` подписана другим вариантом или подписан сценарий из `exclusive_with` —
    выпал; развилка без действующей подписи — ждёт её. Остальных в ответе нет."""
    decisions = {decision["id"]: decision for decision in spec["decision"]}
    chosen = {decision_id: signed[decision_id].get("chosen") for decision_id, decision in decisions.items()
              if signed.get(decision_id, {}).get("hash") == item_hash("decision", decision)}
    approved = {scenario["id"] for scenario in spec["scenario"] if signed.get(scenario["id"], {}).get("verdict") == "approved"
                and signed[scenario["id"]].get("hash") == item_hash("scenario", scenario)}
    states = {}
    for scenario in spec["scenario"]:
        requires = scenario.get("requires") or {}
        decision_id = requires.get("decision")
        partner = next((other for other in exclusive.get(scenario["id"], []) if other in approved), None)
        if decision_id in chosen and chosen[decision_id] != requires.get("option"):
            states[scenario["id"]] = ("dropped", f"выпал: {decision_id} = {chosen[decision_id]}")
        elif partner:
            states[scenario["id"]] = ("dropped", f"выпал: подписан {partner}")
        elif decision_id and decision_id not in chosen:
            states[scenario["id"]] = ("waits_decision", f"ждёт {decision_id}")
    return states


def verdict_hash(item):
    """Хэш того, что владелец видит и оценивает: текст пункта, у pin-пункта ещё и тела тестов."""
    tests = (item.get("pin") or {}).get("tests")
    if tests is None or not item.get("hash"):
        return item.get("hash")
    bodies = ",".join(test.get("body_hash") or "-" for test in tests)
    return hashlib.sha256(f"{item['hash']}|{bodies}".encode()).hexdigest()[:HASH_LENGTH]


def stamp(previous, verdicts, packed, head):
    """Вердикт помечается хэшем пункта, когда владелец меняет оценку, выбор или историю выборов либо ставит оценку заново
    поверх отправленной; заметки, ответы и отправка сохраняют прежнюю пометку — принятый ответ на старый текст не делает
    старый выбор подписью нового."""
    stamped = {}
    for item_id, verdict in verdicts.items():
        old = (previous or {}).get(item_id) or {}
        kept = {key: old[key] for key in ("hash", "head", "at") if key in old}
        if not isinstance(verdict, dict):
            stamped[item_id] = verdict
        elif old and not regiven(old, verdict) and (old.get("v"), old.get("choice"), len(old.get("history") or [])) == (verdict.get("v"), verdict.get("choice"), len(verdict.get("history") or [])):
            stamped[item_id] = {**{key: value for key, value in verdict.items() if key not in ("hash", "head", "at")}, **kept}
        else:
            current = verdict_hash(packed.get(item_id) or {})
            rest = {key: value for key, value in verdict.items() if key not in ("hash", "head", "at")}
            stamped[item_id] = {**rest, **({"hash": current, "head": head} if current else {}), "at": datetime.now().isoformat(timespec="seconds")}
    return stamped


def regiven(old, verdict):
    """Оценка дана заново, хоть и совпала с прежней: страница теряет `sent` оценки, только когда её ставят снова.
    Вопросу `sent` проставляет сервер, страница узнаёт о нём позже — у вопроса пропажа `sent` ничего не значит."""
    return verdict.get("v") in ("ok", "bad") and "sent" in old and "sent" not in verdict


def question_item(item_id, item, verdict):
    """Пункт раунда-вопроса из пакета: то же, что страница кладёт в пачку. Вопрос после ответа агента — `followup_of`
    с раундом этого ответа, как повторная «Ошибка» в пачке."""
    kind = "decision" if "decision" in item else "assumption" if "assumption" in item and "claim" not in item else "claim"
    return {"id": item_id, "kind": kind, "title": item.get("title") or "", "text": item.get("claim") or item.get("decision") or item.get("assumption") or "",
            "code": item.get("code", []), "verdict": "ask", "choice": "ask", "choiceText": verdict.get("choiceText") or "Вопрос",
            "note": (verdict.get("note") or "").strip(), **followup(verdict)}


def followup(verdict):
    last = (verdict.get("history") or [{}])[-1]
    return {"followup_of": last["round"]} if last.get("round") and not last.get("stale") else {}


def send_questions(inputs, verdicts, head, submissions=None):
    """Вердикт «Вопрос» с флагом `ask_now` и непустым текстом уходит агенту сразу отдельным раундом; флаг заменяется на `sent`.
    Снятие пункта рамок `scope:<index>` — так же, раундом `amendment`. Возвращает {id: номер раунда} — страница узнаёт
    из ответа сервера, что вопрос ушёл."""
    packed, sent = packed_items(inputs), {}
    title = (rounds.read_complete_json(Path(inputs) / "pack.json") or {}).get("title", "")
    products = {item["id"]: item for item in (rounds.read_complete_json(Path(inputs) / PRODUCT_PACK) or {}).get("items", [])}
    prior = {r["request"]["submission"]: r["round"] for r in rounds.load_rounds(inputs)
             if r["request"].get("submission")} if submissions else {}
    for item_id, verdict in verdicts.items():
        if not isinstance(verdict, dict) or not verdict.pop("ask_now", False):
            continue
        key = (submissions or {}).get(item_id)
        if key and key in prior:
            verdict["sent"] = sent[item_id] = prior[key]
            if item_id.startswith(PRODUCT_PREFIX):
                verdict["sent_note"] = (verdict.get("note") or "").strip()
            continue
        if item_id.startswith(SCOPE_PREFIX):
            item = amendment_item(item_id, verdict, inputs)
            if item:
                verdict["sent"] = sent[item_id] = rounds.create_round(inputs, [item], head, kind="amendment", submission=key)
            continue
        if not (verdict.get("note") or "").strip():
            continue
        if item_id.startswith(PRODUCT_PREFIX):
            item = product_question(item_id, products.get(item_id[len(PRODUCT_PREFIX):], {}), verdict)
        elif verdict.get("v") != "ask" or verdict.get("sent"):
            continue
        else:
            item = task_question(item_id, title, verdict, verdicts) if item_id.startswith(TASK_PREFIX) else question_item(item_id, packed.get(item_id, {}), verdict)
        verdict["sent"] = sent[item_id] = rounds.create_round(inputs, [item], head, kind="question", submission=key)
        if item_id.startswith(PRODUCT_PREFIX):
            verdict["sent_note"] = verdict["note"].strip()
    return sent


def amendment_item(item_id, verdict, inputs):
    """Пункт раунда `amendment`: владелец снимает пункт non_goals и пишет, что добавляем в задачу. Пока прошлая
    отправка по тому же пункту без ответа, новой нет."""
    what = flat(verdict.get("what"))
    index = int(item_id[len(SCOPE_PREFIX):]) if item_id[len(SCOPE_PREFIX):].isdigit() else None
    scope = {entry.get("index"): entry for entry in (rounds.pack_scope(inputs) or {}).get("non_goals") or []}
    waiting = any(asked.get("id") == item_id for item in rounds.open_rounds(inputs) for asked in item["request"].get("items", []))
    if not what or index not in scope or waiting:
        return None
    return {"id": item_id, "kind": "amendment", "non_goal": scope[index].get("text", ""), "index": index, "what": what}


def product_question(item_id, product, verdict):
    """Поручение агенту из заметки вопроса продукту: id `product:<id>` — ответ видно на карточке вопроса, а не развилки.
    Каждая отправка — новый раунд: заметка меняется, и вопрос можно задать снова."""
    return {"id": item_id, "kind": "product", "title": product.get("title", ""), "text": product.get("question", ""), "code": [],
            "verdict": "ask", "choice": "ask", "note": (verdict.get("note") or "").strip()}


def task_question(item_id, title, verdict, verdicts):
    """Вопрос по задаче целиком, не по пункту: id `task:<n>` — по нему ответ находит свой вопрос. Продолжение
    обсуждения несёт `thread` — ключи цепочки `parent` от корня до этого вопроса — и `thread_rounds` — раунды прежних."""
    thread = task_thread(item_id, verdicts)
    rounds_before = [verdicts[key]["sent"] for key in thread[:-1] if verdicts[key].get("sent")]
    return {"id": item_id, "kind": "task", "title": title, "text": "", "code": [], "verdict": "ask", "choice": "ask",
            "note": (verdict.get("note") or "").strip(), **({"followup_of": verdict["followup_of"]} if verdict.get("followup_of") else {}),
            **({"thread": thread, "thread_rounds": rounds_before} if len(thread) > 1 else {})}


def task_thread(item_id, verdicts):
    thread = [item_id]
    parent = verdicts[item_id].get("parent")
    while isinstance(verdicts.get(parent), dict) and verdicts[parent].get("v") == "ask" and parent not in thread:
        thread.insert(0, parent)
        parent = verdicts[parent].get("parent")
    return thread


def verdict_state(verdict, item):
    """`stale` — оценка дана по прежнему тексту, `legacy` — без пометки хэша (старый пакет), иначе `ok`.
    Без пометки нельзя понять, какой текст видел владелец: у пункта с устаревшей подписью такая оценка устаревшая."""
    if "hash" not in verdict:
        return "stale" if item.get("stale") else "legacy"
    return "ok" if verdict["hash"] == verdict_hash(item) else "stale"


def alternatives(decision):
    """Варианты кроме рекомендации, в порядке черновика: по этому порядку консоль нумерует alt0, alt1…"""
    return [option for option in decision.get("options") or [] if option.get("id") != decision.get("recommendation")]


def load_draft(draft):
    draft = Path(draft)
    loaded = {kind: yaml.safe_load((draft / name).read_text()) or [] if (draft / name).exists() else []
              for kind, name in DRAFT_FILES.items()}
    change = draft / "change.yaml"
    loaded["change"] = (yaml.safe_load(change.read_text()) or {}) if change.exists() else {}
    return loaded


def abandoned(change):
    """Отметка «брошено» из change.yaml строками: дату YAML читает как date, а она идёт в JSON."""
    mark = change.get("abandoned")
    if not mark:
        return None
    mark = mark if isinstance(mark, dict) else {}
    return {key: flat(mark.get(key)) for key in ("at", "by", "reason")}


def abandoned_text(mark):
    head = "Брошено" + "".join(f", {part}" for part in (mark["at"], mark["by"]) if part).replace(",", "", 1)
    return f"{head}: {mark['reason']}" if mark["reason"] else head


def option_at(item, choice, options):
    index = int(choice[3:])
    if index >= len(options):
        raise ValueError(f"{item.get('id')}: варианта {choice} нет в черновике")
    return options[index].get("id")


def rewritten_by(decision, option_id):
    """Сценарии, которые переписывает выбор варианта: явные `rewrites`, иначе все `claims`, кроме реализованного варианта."""
    option = next((option for option in decision.get("options") or [] if option.get("id") == option_id), None)
    if option is None:
        return []
    if "rewrites" in option:
        return list(option["rewrites"] or [])
    implemented = option.get("mark") == "реализовано" or decision.get("implemented") == option_id
    return [] if implemented else list(decision.get("claims") or [])


def choice_rewrites(decision, choice):
    index = re.fullmatch(r"opt(\d+)", choice or "")
    options = decision.get("options") or []
    if not index or int(index[1]) >= len(options):
        return []
    return rewritten_by(decision, options[int(index[1])].get("id"))


def signature(kind, item, verdict, alternatives_of):
    signed = chosen_signature(kind, item, verdict, alternatives_of)
    if signed is None or signed.get("accept_risk") or not verdict.get("clarify") or not signed.get("note"):
        return signed
    note = signed.pop("note")
    return {**signed, "provisional": True, "question": note}


def fresh_note(verdict):
    """Note, совпадающий с прежней оценкой из history, — замечание до ответа агента: ответ его закрыл."""
    note, history = (verdict.get("note") or "").strip(), verdict.get("history")
    return "" if history and note == (history[-1].get("note") or "").strip() else note


def chosen_signature(kind, item, verdict, alternatives_of):
    choice, note = verdict.get("choice"), fresh_note(verdict)
    if verdict.get("v") not in ("ok", "bad") or choice in ("ask", "verify"):
        return None
    if kind == "assumption" and choice == RISK_CHOICE:
        if verdict["v"] != "ok":
            return None
        return {"verdict": "approved", "accept_risk": True, "note": flat(verdict.get("note"))}
    if kind != "decision":
        signed = {"verdict": "approved" if verdict["v"] == "ok" else "rejected", "note": note}
        if verdict.get("via") in ("rule", "fixed"):
            return {**signed, "chosen_via": verdict["via"]}
        return {**signed, "chosen_via": "group"} if choice == "group" else signed
    if choice == "own":
        return {"chosen": "own", "own": (verdict.get("note") or "").strip(), "chosen_via": "manual"}
    if choice and choice.startswith("alt"):
        return {"chosen": option_at(item, choice, alternatives_of(item)), "chosen_via": "manual", "note": note}
    if choice and choice.startswith("opt"):
        chosen = option_at(item, choice, item.get("options") or [])
        return {"chosen": chosen, "chosen_via": "recommendation" if chosen == item.get("recommendation") else "manual", "note": note}
    return {"chosen": item.get("recommendation"), "chosen_via": "recommendation", "note": note}


def awaits_resign(kind, verdict):
    """Принятый ответ на «Ошибку» или «Вопрос» обновил текст пункта: прежняя оценка относится к старому тексту.
    Принимает ответ только pin в пакете задачи; в черновике ответ возвращает пункт к оценке, а `reply` из старых данных
    уходит в `history` при новой оценке. У развилки «Ошибка» — выбор варианта, он остаётся подписью."""
    return kind != "decision" and verdict.get("v") in ("ask", "bad") and (verdict.get("reply") or {}).get("v") == "accept"


def packed_items(pack):
    packed = {}
    for name in PACK_FILES.values():
        data = rounds.read_complete_json(Path(pack) / name) or {}
        packed.update({item["id"]: item for item in (data.get("items", []) if isinstance(data, dict) else data)})
    return packed


def merge(previous, entries, packed, draft):
    """Подписи пунктов вне пакета остаются как были, пункты пакета берутся из новых подписей.
    Порядок — порядок черновика, подписи пунктов, которых в черновике уже нет, — в конце."""
    old = {entry.get("id"): entry for entry in previous or []}
    new = {entry["id"]: entry for entry in entries}
    order = unique_ids([*[item.get("id") for kind in DRAFT_FILES for item in draft[kind]], *old])
    merged = []
    for item_id in order:
        source = new if item_id in packed else old
        if item_id in source:
            merged.append(source[item_id])
    counts = {"kept": sum(1 for item_id in old if item_id not in packed),
              "updated": sum(1 for item_id in new if item_id in old),
              "added": sum(1 for item_id in new if item_id not in old),
              "dropped": [item_id for item_id in old if item_id in packed and item_id not in new]}
    return merged, counts


def unique_ids(ids):
    return list(dict.fromkeys(ids))


def task_meta(pack):
    return rounds.read_complete_json(Path(pack) / TASK_FILE)


def build(pack, draft, by, previous=(), now=None):
    """Подписи по оценкам консоли. Пункт, чей текст изменился после сборки пакета, не подписывается:
    владелец видел другой текст. Групповая подпись «Что не ломаем» действует только на guard-сценарий.
    Пункт пакета задачи, показанный только для чтения, уже подписан — его оценка не трогается, пока владелец не открыл
    развилку заново (`reopened` в оценке или закрытый вопрос продукту `rechosen`); pin-оценки — в pins.yaml."""
    verdicts = {key: value for key, value in (rounds.read_complete_json(Path(pack) / "verdicts.json") or {}).items()
                if not key.startswith((PIN_PREFIX, VERIFY_PREFIX, PRODUCT_PREFIX, TASK_PREFIX, SCOPE_PREFIX))}
    rechosen = {key[len(PRODUCT_PREFIX):] for key, value in (rounds.read_complete_json(Path(pack) / "verdicts.json") or {}).items()
                if key.startswith(PRODUCT_PREFIX) and isinstance(value, dict) and value.get("resolution") == "rechosen"}
    packed = packed_items(pack)
    previous = {entry.get("id"): entry for entry in previous or []}
    at = (now or datetime.now()).strftime("%Y-%m-%dT%H:%M")
    entries, skipped, ungrouped = [], [], []
    for kind in DRAFT_FILES:
        for item in draft[kind]:
            verdict = verdicts.get(item.get("id"))
            if not verdict:
                continue
            current = item_hash(kind, item)
            shown = packed.get(item["id"], {})
            if kind == "assumption" and verdict.get("choice") == "verify":
                existing = current_signature(previous, kind, item)
                if existing and shown:
                    entries.append(existing)
                continue
            if (shown.get("readonly") and item["id"] not in rechosen and not verdict.get("reopened")) or verdict_state(verdict, {"hash": current, "stale": shown.get("stale")}) == "stale":
                continue
            if shown.get("queue_state") == "dropped":
                skipped.append(f"{item['id']}: сценарий {shown.get('queue_reason')}, оценка не применена")
                continue
            if packed.get(item["id"], {}).get("hash") != current:
                skipped.append(f"{item['id']}: текст в черновике изменился после сборки пакета, пересобери draft-pack")
                continue
            if verdict.get("choice") == "group" and item.get("kind") != "guard" and not shown.get("group"):
                ungrouped.append(item["id"])
                skipped.append(f"{item['id']}: групповая подпись «Что не ломаем», а пункт больше не guard — подпиши заново")
                continue
            if awaits_resign(kind, verdict):
                continue
            signed = signature(kind, item, verdict, alternatives)
            if signed is None:
                continue
            entry = {"id": item["id"], "hash": current, "by": by, "at": at,
                     **{key: value for key, value in signed.items() if value != ""},
                     **({"retired": True} if retired_of(item) and signed.get("verdict") == "approved" else {}),
                     **({"rechosen": True} if verdict.get("history") else {})}
            old = previous.get(item["id"])
            if old and {**old, "at": at} == entry:
                entry["at"] = old["at"]
            entries.append(entry)
    unknown = sorted(set(verdicts) - {item.get("id") for kind in DRAFT_FILES for item in draft[kind]})
    skipped += [f"{item_id}: такого пункта в черновике нет" for item_id in unknown]
    return entries, skipped, ungrouped


def unapplied(pack, spec_dir, journal_path=None):
    """Оценки владельца из пакета, которых ещё нет в approvals.yaml и pins.yaml: `sayso approve` не запускали после них.
    Кто и когда подписал, не сравнивается; пометку вопроса продукту снимает его ответ, а не оценка."""
    # pins и pin_pack импортируют approvals: импорт на уровне модуля замкнул бы цикл
    from sayso import pin_pack, pins
    bare = lambda entry: {key: value for key, value in entry.items() if key not in ("by", "at", "provisional", "question")}
    spec_dir, draft = Path(spec_dir), load_draft(spec_dir)
    read = lambda name: (yaml.safe_load((spec_dir / name).read_text()) or []) if (spec_dir / name).exists() else []
    signed = {entry.get("id"): bare(entry) for entry in read("approvals.yaml")}
    found = [entry["id"] for entry in build(pack, draft, "")[0] if signed.get(entry["id"]) != bare(entry)]
    if journal_path and Path(journal_path).exists():
        pinned = [bare(entry) for entry in read(pins.PINS_FILE)]
        tests = pins.build(pack, draft, pin_pack.load_journal(journal_path), "", prefix=PIN_PREFIX)[0]
        found += list(dict.fromkeys(PIN_PREFIX + entry["scenario"] for entry in tests if bare(entry) not in pinned))
    return found


def reworked(entries, draft):
    """Развилки, где владелец выбрал не тот вариант, что исполнитель уже реализовал: они уходят на переделку."""
    chosen = {entry.get("id"): entry.get("chosen") for entry in entries if "chosen" in entry}
    return [f"{item['id']} (реализовано {item['implemented']}, выбрано {chosen[item['id']]})" for item in draft["decision"]
            if item.get("implemented") and item.get("id") in chosen and chosen[item["id"]] != item["implemented"]]


def verdict_report(pack, draft):
    """Устаревшие вердикты и вердикты без хэша: первые не применяются, вторые применяются с предупреждением.
    Устаревшие pin-оценки называет `pins.build` среди пропущенных."""
    verdicts = rounds.read_complete_json(Path(pack) / "verdicts.json") or {}
    packed = packed_items(pack)
    current = {**{item.get("id"): {"hash": item_hash(kind, item), **{key: packed.get(item.get("id"), {}).get(key) for key in ("stale", "readonly")}}
                  for kind in DRAFT_FILES for item in draft[kind]},
               **{item_id: item for item_id, item in packed.items() if item_id.startswith(PIN_PREFIX)}}
    report = {"stale": [], "legacy": []}
    for item_id, verdict in verdicts.items():
        if item_id in current and isinstance(verdict, dict) and verdict.get("v") in ("ok", "bad") and not current[item_id].get("readonly"):
            state = verdict_state(verdict, current[item_id])
            if state == "legacy" or (state == "stale" and not item_id.startswith(PIN_PREFIX)):
                report[state].append(item_id)
    return report


def verify_verdicts(pack, by, now=None):
    """Оценки остатка сверки — не подписи спеки: их разбирают вручную в сценарии и развилки."""
    verdicts = rounds.read_complete_json(Path(pack) / "verdicts.json") or {}
    packed = packed_items(pack)
    at = (now or datetime.now()).strftime("%Y-%m-%dT%H:%M")
    entries = []
    for item_id, verdict in verdicts.items():
        item = packed.get(item_id)
        if not item_id.startswith(VERIFY_PREFIX) or not item or not isinstance(verdict, dict) or verdict.get("v") not in ("ok", "bad"):
            continue
        entries.append({"id": item_id[len(VERIFY_PREFIX):], "kind": item["verify"]["kind"], "verdict": verdict.get("choiceText") or verdict["v"],
                        **({"note": verdict["note"].strip()} if (verdict.get("note") or "").strip() else {}), "by": by,
                        "at": (verdict.get("at") or at)[:16]})
    return entries


def product_records(pack, spec_dir, signed):
    """Статусы вопросов продукту из вердиктов `product:<id>`, слитые с product-questions.yaml по id; вопрос
    сохраняется в записи, чтобы закрытый остался читаемым, когда с подписи снимут `provisional`."""
    path = Path(spec_dir) / PRODUCT_FILE
    records = {record["id"]: record for record in (yaml.safe_load(path.read_text()) or [] if path.exists() else [])}
    pending = {entry.get("id"): entry for entry in signed if entry.get("provisional")}
    verdicts = rounds.read_complete_json(Path(pack) / "verdicts.json") or {}
    for key, verdict in verdicts.items():
        if not key.startswith(PRODUCT_PREFIX) or not isinstance(verdict, dict) or verdict.get("status") not in ("open", "asked", "closed"):
            continue
        item_id = key[len(PRODUCT_PREFIX):]
        previous = records.get(item_id, {})
        if previous.get("status") == "closed" and verdict["status"] != "closed" and verdict.get("reopened_from") != str(previous.get("closed_at", "")):
            continue
        entry = pending.get(item_id, {})
        question = verdict.get("question") or previous.get("question") or entry.get("question")
        identity = verdict.get("signature") or previous.get("signature") or product_signature(entry)
        record = {"id": item_id, "status": verdict["status"],
                  **{field: verdict[field] for field in ("asked_at", "closed_at", "resolution") if verdict.get(field)},
                  **({"note": verdict["note"].strip()} if (verdict.get("note") or "").strip() else {}),
                  **({"question": question} if question else {}),
                  **({"signature": identity} if identity else {})}
        records[item_id] = record
    return list(records.values())


def clear_answered(entries, records):
    """Подтверждённый или снятый вопрос снимает `provisional` и `question` с подписи; хэш не меняется."""
    by_id = {record["id"]: record for record in records}
    return [{key: value for key, value in entry.items() if key not in ("provisional", "question")}
            if entry.get("provisional") and product_record(entry, by_id.get(entry.get("id"), {})).get("status") == "closed" else entry
            for entry in entries]


def product_signature(entry):
    return {key: entry[key] for key in ("hash", "chosen", "own", "verdict") if key in entry}


def product_record(entry, record):
    if not record or not entry.get("provisional"):
        return record
    same_question = flat(entry.get("question")) == flat(record.get("question"))
    identity = product_signature(entry)
    same_signature = identity and identity == record.get("signature")
    if (record.get("question") and not same_question) or (record.get("signature") and not same_signature):
        return {}
    confirmed = same_question and same_signature and record.get("resolution") in ("confirmed", "withdrawn")
    return {} if record.get("status") == "closed" and not confirmed else record


def product_questions(draft, signed, records):
    by_id = {item["id"]: item for kind in DRAFT_FILES for item in draft[kind]}
    pending = [item_id for item_id, entry in signed.items() if entry.get("provisional") and entry.get("question")]
    for item_id in dict.fromkeys([*pending, *records]):
        if item_id in by_id:
            entry = signed.get(item_id, {})
            yield by_id[item_id], entry, product_record(entry, records.get(item_id, {}))


def main(argv=None, prog=None):
    parser = argparse.ArgumentParser(prog=prog, description="Подписи владельца по оценкам консоли: approvals.yaml для черновика спеки")
    parser.add_argument("--pack", required=True, help="каталог пакета консоли с verdicts.json; у пакета задачи pin-оценки уходят в pins.yaml")
    parser.add_argument("--draft", required=True, help="каталог черновика: scenarios.yaml, decisions.yaml, assumptions.yaml")
    parser.add_argument("--by", required=True, help="кто подписывает")
    parser.add_argument("--out", help="куда записать; по умолчанию approvals.yaml в каталоге черновика")
    parser.add_argument("--replace", action="store_true",
                        help="перезаписать файл подписями только этого пакета; по умолчанию подписи пунктов вне пакета сохраняются")
    args = parser.parse_args(argv)
    out = Path(args.out) if args.out else Path(args.draft) / "approvals.yaml"
    previous = (yaml.safe_load(out.read_text()) or []) if out.exists() else []
    draft = load_draft(args.draft)
    try:
        entries, skipped, ungrouped = build(args.pack, draft, args.by, previous)
    except ValueError as error:
        print(error, file=sys.stderr)
        return 1
    task = task_meta(args.pack)
    if not args.replace:
        entries, counts = merge(previous, entries, {entry["id"] for entry in entries} if task else packed_items(args.pack), draft)
    records = product_records(args.pack, args.draft, [*previous, *entries]) if task else []
    if records:
        entries = clear_answered(entries, records)
        (Path(args.draft) / PRODUCT_FILE).write_text(yaml.safe_dump(records, allow_unicode=True, sort_keys=False, width=1000))
        print(f"Вопросы продукту: открыто {sum(1 for record in records if record['status'] == 'open')}, "
              f"задано {sum(1 for record in records if record['status'] == 'asked')}, закрыто {sum(1 for record in records if record['status'] == 'closed')}; "
              f"файл {Path(args.draft) / PRODUCT_FILE}")
    out.write_text(yaml.safe_dump(entries, allow_unicode=True, sort_keys=False, width=1000) if entries else "[]\n")
    for line in skipped:
        print(f"Пропущено: {line}")
    report = verdict_report(args.pack, draft)
    if report["stale"]:
        print(f"Устаревшие вердикты ({len(report['stale'])}): {', '.join(f'{item_id} (подписан по прежнему тексту)' for item_id in report['stale'])}")
    if report["legacy"]:
        print(f"Предупреждение: вердикты без хэша пункта, применены как есть ({len(report['legacy'])}): {', '.join(report['legacy'])}")
    approved = sum(1 for entry in entries if entry.get("verdict") == "approved" or "chosen" in entry)
    provisional = sum(1 for entry in entries if entry.get("provisional"))
    if not args.replace:
        print(f"сохранено прежних: {counts['kept']}, обновлено: {counts['updated']}, добавлено: {counts['added']}")
        if counts["dropped"]:
            print(f"Подпись снята, в пакете нет оценки ({len(counts['dropped'])}): {', '.join(counts['dropped'])}")
    print(f"Подписей: {len(entries)}, из них утверждено или выбрано: {approved}, предварительных: {provisional}; файл {out}")
    signed = {entry["id"] for entry in entries}
    unsigned = [item["id"] for kind in DRAFT_FILES for item in draft[kind] if item.get("id") not in signed]
    print(f"Без подписи ({len(unsigned)}): {', '.join(unsigned) or 'нет'}")
    rework = reworked(entries, draft)
    if rework:
        print(f"Выбрано не реализованное ({len(rework)}): {', '.join(rework)}")
    if ungrouped:
        print(f"Групповая подпись снята, пункт не guard ({len(ungrouped)}): {', '.join(ungrouped)}")
    if task:
        # pins импортирует approvals: импорт на уровне модуля замкнул бы цикл
        from sayso import pins
        pins.approve_task(args.pack, args.draft, task["journal"], args.by, PIN_PREFIX)
        checked = verify_verdicts(args.pack, args.by)
        if checked:
            target = Path(args.draft) / VERIFY_FILE
            target.write_text(yaml.safe_dump(checked, allow_unicode=True, sort_keys=False, width=1000))
            print(f"Оценки остатка сверки ({len(checked)}): {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
