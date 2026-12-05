import argparse
import json
from pathlib import Path
import re
import subprocess
import sys

import yaml

from sayso import adapters, approvals, archive, config, draft_pack, effective, files, freshness, mutations_plan, pin_pack, pins, questions, rounds, test_coverage, weakening
from sayso.freshness import repo_extras

SECTIONS = ("forks", "tests", "resign", "retire", "unverified", "verify", "optional", "signed", "retired")
RISK_ORDER = {"high": 0, "medium": 1, "low": 2}
PIN_VERDICTS = {"approved": "тест про это", "rejected": "не про это"}
DRAFT_KINDS = ("scenario", "decision", "assumption")
VERIFY_FLOW = {"id": "verify", "title": "Проверка: остаток сверки", "files": []}
WEAKENING_FLOW = {"id": "weakening", "title": "Что ослабло", "files": []}
UNVERIFIED_FLOW = {"id": "unverified", "title": "Подписано, не проверено", "files": []}
SCENARIO_GAPS = {"contradicted": "код делает не то, что заказано", "partial": "сделано частично", "not_built": "не сделано"}
VERIFY_KINDS = {
    "scenario": ("сверка · сценарий", [("ok", "Принять, как сделано"), ("bad", "Не так — переделать по спеке"), ("ask", "Вопрос")]),
    "hidden": ("скрытое поведение", [("ok", "Так и надо — в спеку"), ("bad", "Не так — переделать"), ("ask", "Вопрос")]),
    "decision": ("решение карты", None),
    "assumption": ("допущение карты", [("ok", "Верно — в спеку"), ("bad", "Неверно — опишу"), ("ask", "Вопрос")]),
    "mutation": ("мутация выжила", [("ok", "Допустимо, тест не нужен"), ("bad", "Нужен тест"), ("ask", "Вопрос")]),
    "weakening": ("тесты ослаблены", [("ok", "Верно — ослабление оправдано"), ("bad", "Ошибка"), ("ask", "Вопрос")]),
}
TRIAGE_FIELDS = ("status", "class", "why")
HISTORY_DEPTH = 200
PACK_ARGS = "pack.yaml"
ITEM_ID = re.compile(r"\b[SDA]-\d+-R?\d+\b")
AMENDMENT_ID = re.compile(r"\bAM-\d+-\d+\b")
KIND_MARKS = {"changed": "меняет текущее", "guard": "не ломаем"}
ASSUMPTION_WORDS = {"confirmed": "подтверждено", "contradicted": "опровергнуто", "unverified": "не проверено",
                    "accepted_risk": "риск принят, поведение не проверено", "rejected": "допущение отклонено"}
JUDGE_VERDICTS = ("protects", "does_not_protect", "unsure")


def read_yaml(path):
    return (yaml.safe_load(path.read_text()) or []) if path.exists() else []


def signed_text(entry):
    text = f"{draft_pack.signature_text(entry)}, {entry.get('by')} {entry.get('at')}"
    return f"{text}; предварительно, вопрос продукту: {approvals.flat(entry.get('question'))}" if entry.get("provisional") else text


def spec_items(git, sha, path, parsed):
    shown = git("show", f"{sha}:{path}")
    text = shown.stdout if shown.returncode == 0 else ""
    if text not in parsed:
        try:
            loaded = yaml.safe_load(text) or []
        except yaml.YAMLError:
            loaded = []
        parsed[text] = {item.get("id"): item for item in loaded if isinstance(item, dict)}
    return parsed[text]


def signed_versions(root, spec_dir, wanted):
    """Подписанные версии пунктов из истории git каталога спеки. `wanted` — {id: (вид, хэш подписи)} → {id: {"item": пункт
    в последней версии с этим хэшем, "changes": темы коммитов, менявших пункт после неё, от новых к старым}}.
    Один `git show` на файл коммита, одинаковое содержимое разбирается один раз; спека вне репозитория — пусто."""
    try:
        base = Path(spec_dir).resolve().relative_to(Path(root).resolve())
    except ValueError:
        return {}
    git = lambda *args: subprocess.run(["git", *args], cwd=root, capture_output=True, text=True)
    kinds = {kind for kind, _ in wanted.values()}
    parsed, found, newer, changes = {}, {}, {}, {item_id: [] for item_id in wanted}
    for line in git("log", f"-n{HISTORY_DEPTH}", "--format=%H %s", "--", str(base)).stdout.splitlines():
        sha, _, subject = line.partition(" ")
        items = {item_id: item for kind in kinds for item_id, item in spec_items(git, sha, base / approvals.DRAFT_FILES[kind], parsed).items()}
        for item_id, (kind, signed_hash) in wanted.items():
            if item_id in found:
                continue
            current = approvals.item_hash(kind, items[item_id]) if item_id in items else None
            if item_id in newer and newer[item_id][0] != current:
                changes[item_id].append(newer[item_id][1])
            if current == signed_hash:
                found[item_id] = {"item": items[item_id], "changes": changes[item_id]}
            newer[item_id] = (current, subject)
        if len(found) == len(wanted):
            break
    return found


def resign_edit(kind, old, current):
    """Правка с подписи: пословный дифф полей подписи и, если менялось, краткого описания."""
    edit = draft_pack.edit_summary(kind, {key: draft_pack.field_text(old, key) for key, _ in draft_pack.EDIT_FIELDS[kind]}, current)
    before, after = approvals.flat(old.get("summary")), approvals.flat(current.get("summary"))
    return {**edit, "summary": {"signed": before, "ops": draft_pack.word_ops(before, after)}} if before != after else edit


def decision_review(decision, source, scenarios, entry, old):
    """Прежний выбор — только по подписанному тексту; последствия — по существующим связям и правилам rewrites."""
    previous = {"choice": draft_pack.signature_text(entry), "by": entry.get("by"), "at": entry.get("at"), "available": old is not None}
    if old is not None:
        previous["choice"] = questions.chosen_text(old, entry)
        option = next((option for option in old.get("options") or [] if option.get("id") == entry.get("chosen")), {})
        previous["consequence"] = approvals.flat(option.get("consequence"))
    effects = []
    for option in decision.get("options") or []:
        rewrites = approvals.rewritten_by(decision, option["id"])
        dependent = []
        for scenario in scenarios:
            requires = scenario.get("requires") or {}
            branch = requires.get("decision") == decision["id"]
            if not (branch or scenario["id"] in rewrites or scenario["id"] in (source.get("scenarios") or [])
                    or decision["id"] in (scenario.get("decisions") or []) or scenario.get("rule") == decision["id"]):
                continue
            dependent.append({"id": scenario["id"], "title": approvals.flat(scenario.get("title")), "then": approvals.flat(scenario.get("then")),
                              "rewritten": scenario["id"] in rewrites,
                              **({"branch": "selected" if requires.get("option") == option["id"] else "other"} if branch else {})})
        effects.append({**option, "scenarios": dependent})
    return {"previous": previous, "recommendation": source.get("recommendation"), "implemented": source.get("implemented"), "options": effects}


def amendment_after(item, changes, known):
    """Поправка рамок, после которой пункт переписан: поле `amendments` пункта главнее AM-id в темах коммитов правки."""
    mentioned = [*(item.get("amendments") or []), *(found for subject in changes for found in AMENDMENT_ID.findall(subject))]
    return next((amendment for amendment in mentioned if amendment in known), None)


def related_ids(spec, claims):
    """Связанные пункты спеки: у сценария — его развилки, негативный и позитивный братья, допущения; у развилки —
    сценарии, id из context, supersedes в обе стороны; у допущения — сценарии, которые на него опираются."""
    scenarios = {item["id"]: item for item in spec["scenario"]}
    decisions = {item["id"]: item for item in spec["decision"]}
    linked = {claim["id"]: claim.get("assumptions") or [] for claim in claims}
    related = {}
    for scenario_id, scenario in scenarios.items():
        family = [other_id for other_id, other in scenarios.items() if other_id != scenario_id and
                  (other.get("negative_of") == scenario_id or (scenario.get("negative_of") and other.get("negative_of") == scenario.get("negative_of")))]
        named_by = [decision_id for decision_id, decision in decisions.items() if scenario_id in (decision.get("scenarios") or [])]
        related[scenario_id] = [*(scenario.get("decisions") or []), *named_by, *([scenario["negative_of"]] if scenario.get("negative_of") else []), *family,
                                *linked.get(scenario_id, [])]
    for decision_id, decision in decisions.items():
        related[decision_id] = [*(decision.get("scenarios") or []), *ITEM_ID.findall(str(decision.get("context") or "")),
                                *([decision["supersedes"]] if decision.get("supersedes") else []),
                                *[other_id for other_id, other in decisions.items() if other.get("supersedes") == decision_id]]
    for assumption in spec["assumption"]:
        related[assumption["id"]] = [scenario_id for scenario_id, assumptions in linked.items() if assumption["id"] in assumptions]
    return {item_id: [other for other in draft_pack.unique(ids) if other != item_id] for item_id, ids in related.items()}


def decided_summary(spec, items, flows, signed):
    """«Итог»: подписанное по потокам — сценарии, развилки с выбранным вариантом, допущения; неподписанное — строкой в конце потока."""
    raw = {item["id"]: item for kind in DRAFT_KINDS for item in spec[kind]}
    spec_items = [item for item in items if item["id"] in raw and item.get("phase") in ("spec", "forks")]
    titles = {flow["id"]: flow["title"] for flow in flows}
    order = [flow["id"] for flow in flows if flow["id"] != VERIFY_FLOW["id"]] + [""]
    sections = []
    for flow_id in order:
        members = sorted((item for item in spec_items if item.get("queue_flow", "") == flow_id), key=lambda item: item["order"])
        if not members:
            continue
        lines = {"scenarios": [], "decisions": [], "assumptions": []}
        for item in members:
            if not item.get("readonly") or item["section"] == "retired":
                continue
            source, entry = raw[item["id"]], signed.get(item["id"], {})
            line = {"id": item["id"], "title": approvals.flat(source.get("title")), "summary": approvals.flat(source.get("summary")),
                    **({"product": True} if entry.get("provisional") else {})}
            if "decision" in item:
                lines["decisions"].append({**line, "chosen": questions.chosen_text(source, entry)})
            elif "assumption" in item:
                lines["assumptions"].append({**line, "status": ASSUMPTION_WORDS[approvals.assumption_outcome(source, entry)]})
            else:
                lines["scenarios"].append({**line, **({"mark": KIND_MARKS[source["kind"]]} if source.get("kind") in KIND_MARKS else {})})
        sections.append({"flow": flow_id, "title": titles.get(flow_id, "Общее") if flow_id else "Общее", **lines,
                         "waiting": [item["id"] for item in members if not item.get("readonly") and item.get("queue_state") != "dropped"]})
    count = sum(len(section[key]) for section in sections for key in ("scenarios", "decisions", "assumptions"))
    return {"count": count, "flows": sections, "markdown": decided_markdown(sections)}


def decided_line(line, head):
    tail = "".join(f" _({note})_" for note in (line.get("mark"), "вопрос продукту" if line.get("product") else None) if note)
    return f"- {head}{line['summary'] or line['title']}{tail}"


def decided_markdown(sections):
    lines = []
    for section in sections:
        lines.append(f"## {section['title']}")
        lines += [decided_line(line, f"{line['id']} · ") for line in section["scenarios"]]
        lines += [decided_line(line, f"{line['id']} → {line['chosen']}. ") for line in section["decisions"]]
        lines += [decided_line(line, f"{line['id']} ({line['status']}) · ") for line in section["assumptions"]]
        if section["waiting"]:
            lines.append(f"- ждут решения: {', '.join(section['waiting'])}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def mark_spec(item, entry):
    """Пункт спеки: без подписи — к развилкам, подписан по прежнему тексту — к переподписи, подписан — только для чтения.
    Снятый пункт (`retired`) без подписи снятия — к подписи снятия, со снятием подписанным — только для чтения вне очереди."""
    current = entry is not None and entry.get("hash") == item["hash"]
    if item.get("retired") and not current:
        return {**item, "phase": "spec", "section": "retire", "queue": True, "mode": "draft",
                **({"stale": draft_pack.signed_as(entry), "resign_at": entry.get("at")} if entry else {})}
    if item.get("retired") and entry.get("verdict") == "approved":
        return {**item, "phase": "spec", "section": "retired", "queue": False, "mode": "draft", "readonly": True, "signed": signed_text(entry)}
    if entry is None:
        return {**item, "phase": "forks", "section": "forks", "queue": True, "mode": "draft"}
    if entry.get("hash") != item["hash"]:
        return {**item, "phase": "spec", "section": "resign", "queue": True, "mode": "draft", "stale": draft_pack.signed_as(entry), "resign_at": entry.get("at")}
    return {**item, "phase": "spec", "section": "signed", "queue": False, "mode": "draft", "readonly": True, "signed": signed_text(entry)}


def mark_unverified(item, assumption, entry):
    """Подписанное допущение, которое gate считает долгом, — в очередь: подпись формулировки его не проверяет.
    Закрыть его может только агент проверкой или владелец, приняв риск."""
    current = entry if entry and entry.get("hash") == item["hash"] else None
    item = {**item, "verification_outcome": approvals.assumption_outcome(assumption, current)}
    if item["section"] != "signed" or not approvals.assumption_debt(assumption, current):
        return item
    verify = assumption.get("verify_by")
    return {**{key: value for key, value in item.items() if key != "readonly"}, "section": "unverified", "queue": True,
            "unverified": draft_pack.VERIFY_WORDS.get(verify, verify) if verify else "способ не указан"}


def mark_branches(spec, signed, claims, decisions):
    """Поля ветвей и правил для страницы. Выпавший сценарий остаётся `readonly`, если был подписан: валидатор это ловит."""
    exclusive = approvals.exclusive_pairs(spec["scenario"])
    states = approvals.branch_states(spec, signed, exclusive)
    scenarios = {scenario["id"]: scenario for scenario in spec["scenario"]}
    for item in claims:
        scenario = scenarios.get(item["id"])
        if scenario is None:
            continue
        state, reason = states.get(item["id"], (None, ""))
        if state == "dropped" or (state == "waits_decision" and not item.get("readonly")):
            item["queue"] = False
            item.pop("group", None)
        else:
            state = "signed" if item.get("readonly") else "stale" if item["section"] == "resign" else "queued"
            reason = ""
        item.update({"rule": scenario.get("rule"), "requires": scenario.get("requires"), "exclusive_with": exclusive.get(item["id"], []),
                     "queue_state": state, "queue_reason": reason})
    kinds = {decision["id"]: decision.get("kind") for decision in spec["decision"]}
    for item in decisions:
        item.update({"is_rule": kinds.get(item["id"]) == "rule", "blocking": bool(item.get("blocking")),
                     "rule_scenarios": [scenario["id"] for scenario in spec["scenario"] if scenario.get("rule") == item["id"]]})


def pin_status(claim, pinned):
    """Тесты сценария подписаны, если на каждый есть подпись с хэшем текущего тела."""
    tests = claim["pin"]["tests"]
    entries = [pinned.get((claim["scenario"], *pin_pack.test_key(test).values())) for test in tests]
    if tests and all(entry and test.get("body_hash") and entry.get("body_hash") == test["body_hash"] for entry, test in zip(entries, tests)):
        rejected = [entry for entry in entries if entry.get("verdict") == "rejected"]
        first = (rejected or entries)[0]
        text = f"{PIN_VERDICTS['rejected']}: {first.get('note', '')}" if rejected else PIN_VERDICTS["approved"]
        return {"section": "signed", "queue": False, "readonly": True, "signed": f"{text}, {first.get('by')} {first.get('at')}"}
    previous = next((entry for entry in entries if entry), None)
    rejected = next((entry for entry in entries if entry and entry.get("verdict") == "rejected"), None)
    if rejected:
        stale = {"stale": f"прежняя подпись: не про это · тесты изменились ({rejected.get('by')} {rejected.get('at')})",
                 "pin_reason": {"kind": "rejected", "at": rejected.get("at")}}
    elif previous:
        stale = {"stale": f"тесты изменились после подписи: было «{PIN_VERDICTS.get(previous.get('verdict'), previous.get('verdict'))}», "
                          f"{previous.get('by')} {previous.get('at')}", "pin_reason": {"kind": "changed", "at": previous.get("at")}}
    else:
        stale = {"pin_reason": {"kind": "first"}}
    queued = claim.get("risk") == "high" or previous is not None
    return {"section": "tests" if queued else "optional", "queue": queued, **stale}


def mutation_items(paths):
    """Результаты мутаций из mutations.json (файлы или каталоги с ними, через запятую); по одной правке берётся самый свежий файл."""
    results = {}
    for path in freshness.mutation_paths(paths):
        data = json.loads(path.read_text())
        for item in data.get("items", []) if isinstance(data, dict) else data:
            results[(item.get("file"), item.get("old"), item.get("new"))] = item
    return results


def mutation_result(results, mutation):
    """Результат мутации журнала по file, old, new — в том числе после переписывания условия `mutations-plan`."""
    rewritten = mutations_plan.rewrite_constant(mutation)
    return (results.get((mutation.get("file"), mutation.get("old"), mutation.get("new")))
            or results.get((rewritten.get("file"), rewritten.get("old"), rewritten.get("new"))) or {})


def judge_items(path):
    """Вердикты судьи из judge.yaml: {(сценарий, модуль, сьют, имя): запись}."""
    return {(entry.get("scenario"), *pin_pack.test_key(entry.get("test") or {}).values()): entry for entry in read_yaml(Path(path))}


def judge_verdict(scenario_id, tests, judged):
    """Судья по тестам сценария: `protects`, только если защищает каждый тест по его текущему телу; иначе первый
    вердикт хуже. Тест без вердикта при других оценённых — `unsure`. Ни одного вердикта — None."""
    entries = [judged.get((scenario_id, *pin_pack.test_key(test).values())) for test in tests]
    if not any(entries):
        return None
    verdicts = []
    for test, entry in zip(tests, entries):
        if entry is None:
            verdicts.append(("unsure", f"судья не оценил {test['name']}"))
        elif not test.get("body_hash"):
            verdicts.append(("unsure", f"полное тело не определено: {test['name']}"))
        elif entry.get("body_hash") != test.get("body_hash"):
            verdicts.append(("stale", ""))
        else:
            verdicts.append((entry.get("verdict") if entry.get("verdict") in JUDGE_VERDICTS else "unsure", approvals.flat(entry.get("why"))))
    worse = [verdict for verdict in verdicts if verdict[0] != "protects"]
    if worse:
        return {"judge": worse[0][0], "judge_why": worse[0][1]}
    return {"judge": "protects", "judge_why": "; ".join(why for _, why in verdicts if why)}


def pin_evidence(record, risk, results, tests, judged=None):
    """Доказательства теста: красный прогон из журнала и судьба его мутаций; хватает — подпись по доказательствам.
    `pending` — мутации в журнале есть, но ни у одной нет результата прогона; `none` — мутаций в журнале нет.
    Мутацию, которую исполнитель прогнал вручную (`verified: true`) и которой нет в результатах, считаем пойманной.
    Тело каждого теста должно найтись в worktree: подписывать нечего, если его нет. У `high` без мутации в журнале её
    место занимает судья — улика слабее мутации, поэтому не подменяет и мутацию, которую ещё не прогнали."""
    statuses = [mutation_result(results, mutation).get("status") or ("killed" if mutation.get("verified") else None)
                for mutation in record["mutations"]]
    mutation = "survived" if "survived" in statuses else "killed" if "killed" in statuses else "pending" if statuses else "none"
    red = any(red.get("how") for red in record["reds"])
    found = bool(tests) and all(test["found"] for test in tests)
    incomplete = [test["name"] for test in tests if test.get("truncated")]
    judge = judge_verdict(record["scenario"], tests, judged or {}) if risk == "high" and not record["mutations"] else None
    proven = mutation == "killed" or risk != "high" or (judge or {}).get("judge") == "protects"
    return {"red": red, "mutation": mutation, "found": found, "enough": found and not incomplete and red and proven,
            **({"incomplete": incomplete} if incomplete else {}), **(judge or {})}


def documented_only(record):
    """Запись без тестов с пометкой docs или заметкой: сценарий проверяется документом, подписи теста не требует."""
    return not record["tests"] and (any(red.get("how") == "docs" for red in record["reds"]) or bool(record["notes"]))


def pin_items(spec, journal, locate, flow_by_scenario, pinned, signed=None, results=None, extra_prefixes=(), judged=None):
    """`signed` — подписи approvals.yaml: дата подписи сценария показывается на карточке его теста; `judged` — вердикты судьи."""
    scenarios = {item["id"]: item for item in spec["scenario"]}
    items = []
    for record in pin_pack.merge_journal(journal):
        scenario = scenarios.get(record["scenario"])
        if scenario is None or approvals.retired_of(scenario):
            continue
        record["mutations"] = [{**mutation, **{key: result[key] for key in TRIAGE_FIELDS if result.get(key)}}
                               for mutation in record["mutations"] for result in [mutation_result(results or {}, mutation)]]
        tests = []
        for test in record["tests"]:
            repo = test.get("repo") or str(test.get("module") or "").partition("/")[0]
            tests.append({**pin_pack.pinned_test(test, locate(test)), **({"repo": repo} if repo in extra_prefixes else {})})
        claim = pin_pack.pin_claim(scenario, flow_by_scenario[scenario["id"]], tests,
                                   {key: record[key] for key in ("reds", "green", "commits", "mutations")})
        claim = {**claim, "id": approvals.PIN_PREFIX + scenario["id"], "scenario": scenario["id"], "phase": "tests", "mode": "pin",
                 **({"scenario_signed_at": signed[scenario["id"]]["at"]} if (signed or {}).get(scenario["id"], {}).get("at") else {})}
        if documented_only(record):
            items.append({**claim, "evidence": {"level": "none", "refs": []}, "section": "signed", "queue": False, "readonly": True, "docs": True,
                          "signed": f"проверяется документом: {'; '.join(record['notes']) or 'docs'}"})
            continue
        items.append({**claim, **pin_status(claim, pinned), "evidence_of": pin_evidence(record, scenario.get("risk"), results or {}, tests, judged)})
    return items


def queue_order(items, spec_order, flow_rank=None):
    """Сначала блокирующие развилки, правила и допущения, затем остальное. Очередь по потокам в порядке tour, внутри
    потока — по сценариям спеки: сценарий, его развилки, допущения и тест. Решение — в потоке первого из своих сценариев, допущение — первого сценария, который на него ссылается; без
    сценария — «общее» в конце; подписанные, но непроверенные допущения — своей группой после всего. Пункт получает
    `queue_flow`; пустой — «общее»."""
    scenarios = {item["id"]: item for item in items if "claim" in item and "pin" not in item and "verify" not in item}
    by_assumption = {}
    for scenario_id in sorted(scenarios, key=lambda scenario_id: spec_order.get(scenario_id, len(spec_order))):
        for assumption_id in scenarios[scenario_id].get("assumptions") or []:
            by_assumption.setdefault(assumption_id, scenario_id)
    rank = flow_rank or {}

    def anchor(item):
        if "verify" in item:
            return None
        if "claim" in item:
            return item.get("scenario", item["id"])
        if "decision" in item:
            return next((scenario_id for scenario_id in item.get("claims") or [] if scenario_id in scenarios), None)
        return by_assumption.get(item["id"])

    def kind(item):
        return 4 if "verify" in item else 3 if "pin" in item else 0 if item["id"] in scenarios else 1 if "decision" in item else 2

    for item in items:
        scenario_id = anchor(item)
        if item["section"] == "unverified":
            item["queue_flow"] = UNVERIFIED_FLOW["id"]
            continue
        item["queue_flow"] = item.get("flow", "") if "claim" in item or "verify" in item else scenarios[scenario_id]["flow"] if scenario_id else ""

    def first(item):
        if "verify" in item:
            return False
        return ("decision" in item and bool(item.get("blocking") or item.get("is_rule"))) or ("assumption" in item and "claim" not in item)

    def key(item):
        scenario_id = anchor(item)
        flow = rank.get(item["queue_flow"], len(rank)) if item["queue_flow"] else len(rank) + 1
        return (2 if item["section"] == "unverified" else 0 if first(item) else 1, flow,spec_order.get(scenario_id, len(spec_order)) if scenario_id else 0, kind(item),
                RISK_ORDER.get(item.get("risk"), 3) if item["section"] == "optional" else 0,
                spec_order.get(item.get("scenario", item["id"]), len(spec_order)))
    for number, item in enumerate(sorted(items, key=key)):
        item["order"] = number


def test_lock(spec, signed, rework_done):
    """Тесты подписываются один раз, в конце: пока есть решение без действующей подписи или выбор владельца,
    отличный от реализованного варианта, а ведущий не принял переделку, подпись тестов закрыта."""
    forks = [decision["id"] for decision in spec["decision"]
             if signed.get(decision["id"], {}).get("hash") != approvals.item_hash("decision", decision)]
    reworks = [decision["id"] for decision in spec["decision"] if decision.get("implemented") and decision["id"] not in rework_done
               and "chosen" in signed.get(decision["id"], {}) and signed[decision["id"]]["chosen"] != decision["implemented"]]
    return {"tests_locked": bool(forks or reworks), "open_forks": forks, "open_reworks": reworks}


def load_slots(path):
    data = yaml.safe_load(Path(path).read_text()) or {}
    return list((data.get("dimensions") or {}).items()), data.get("scenarios") or {}


def slot_cells(dimensions, values):
    return [{"key": key, "label": label, "value": str(values[key]) if values.get(key) not in (None, "") else "—"} for key, label in dimensions]


def mark_experiment(items, count):
    """Эксперимент читаемости: первые `count` high-тестов очереди — вариант B, остальные — A. У тестов со слотами
    `slot_diff` — ключи слотов, отличные от предыдущего теста со слотами в том же потоке; null — первый в потоке."""
    previous = {}
    for number, item in enumerate(sorted((item for item in items if item["section"] == "tests"), key=lambda item: item["order"])):
        item["variant"] = "B" if number < count else "A"
        if "slots" in item:
            before = previous.get(item["flow"])
            item["slot_diff"] = None if before is None else [cell["key"] for cell, old in zip(item["slots"], before["slots"]) if cell["value"] != old["value"]]
            previous[item["flow"]] = item


def read_items(path):
    data = json.loads(path.read_text()) if path.exists() else []
    return data.get("items", []) if isinstance(data, dict) else data


def verify_meta(kind, source_id, note):
    label, choices = VERIFY_KINDS[kind]
    return {"id": approvals.VERIFY_PREFIX + source_id, "flow": VERIFY_FLOW["id"], "phase": "check", "section": "verify", "queue": True,
            "mode": "verify", "verify": {"kind": kind, "label": label, "note": note,
                                         **({"choices": [{"v": v, "title": title} for v, title in choices]} if choices else {})}}


def verify_items(verify_dir, spec):
    """Остаток сверки Verify из пакета карты: сценарии contradicted/partial/not_built, скрытые утверждения,
    новые решения и допущения карты, выжившие мутации. Возвращает (утверждения, решения, допущения)."""
    verify_dir = Path(verify_dir)
    compare = yaml.safe_load((verify_dir / "compare.yaml").read_text()) or {}
    map_claims = {item["id"]: item for item in read_items(verify_dir / "claims.json")}
    map_decisions = {item["id"]: item for item in read_items(verify_dir / "decisions.json")}
    map_assumptions = {item["id"]: item for item in read_items(verify_dir / "assumptions.json")}
    scenarios = {item["id"]: item for item in spec["scenario"]}
    claims, decisions, assumptions = [], [], []
    for row in compare.get("scenarios") or []:
        scenario = scenarios.get(row.get("id"))
        if row.get("status") not in SCENARIO_GAPS or scenario is None:
            continue
        tests = list(row.get("tests") or [])
        claims.append({
            **verify_meta("scenario", row["id"], f"{SCENARIO_GAPS[row['status']]}: {approvals.flat(row.get('note'))}"),
            "scenario": row["id"], "title": scenario.get("title"), "risk": scenario.get("risk"), "assumptions": [], **draft_pack.summary_of(scenario),
            "claim": f"Дано {approvals.flat(scenario.get('given'))} / Когда {approvals.flat(scenario.get('when'))} / Тогда {approvals.flat(scenario.get('then'))}",
            **{key: approvals.flat(scenario.get(key)) for key in ("given", "when", "then")},
            "code": draft_pack.unique(ref for claim_id in row.get("claims") or [] for ref in map_claims.get(claim_id, {}).get("code", [])),
            "evidence": {"level": "unit-test" if tests else "none", "refs": tests}})
    for row in compare.get("claims") or []:
        claim = map_claims.get(row.get("id"))
        if row.get("status") == "hidden" and claim:
            claims.append({**verify_meta("hidden", claim["id"], approvals.flat(row.get("note"))), "title": claim.get("title"), "claim": claim.get("claim"),
                           "risk": claim.get("risk") or "medium", "code": claim.get("code", []), "assumptions": [],
                           "evidence": claim.get("evidence") or {"level": "none", "refs": []}})
    for row in compare.get("decisions") or []:
        decision = map_decisions.get(row.get("id"))
        if row.get("status") == "new" and decision:
            decisions.append({**decision, **verify_meta("decision", decision["id"], approvals.flat(row.get("note"))), "claims": [], "assumptions": []})
    for row in compare.get("assumptions") or []:
        assumption = map_assumptions.get(row.get("id"))
        if row.get("status") == "new" and assumption:
            assumptions.append({**assumption, "title": assumption.get("title") or draft_pack.short_title(assumption.get("assumption")),
                                **verify_meta("assumption", assumption["id"], approvals.flat(row.get("note")))})
    for mutation in read_items(verify_dir / "mutations.json"):
        if mutation.get("status") == "survived":
            claims.append({**verify_meta("mutation", mutation["id"], f"{mutation.get('old')} → {mutation.get('new')}: ни один тест не упал"),
                           "title": f"Мутация выжила: {Path(mutation.get('file', '')).name}",
                           "claim": mutation.get("claim") or f"Правка в {mutation.get('file')} не ломает ни одного теста",
                           "risk": "high", "code": [mutation["file"]] if mutation.get("file") else [], "assumptions": [],
                           "evidence": {"level": "none", "refs": []},
                           **({"triage": {key: mutation[key] for key in ("class", "why") if mutation.get(key)}} if mutation.get("class") else {})})
    return claims, decisions, assumptions


def weakening_items(path):
    """Файлы с открытыми находками — пункты вкладки «Тесты», группа «Что ослабло»; «верно» — ослабление оправдано.
    Номер w<n> — позиция файла во всём weakening.json: отсев объяснённых не сдвигает подписи. Файлы, где объяснено всё, —
    одним пунктом только для чтения."""
    entries = weakening.load(path)
    items = []
    for number, entry in enumerate(entries, 1):
        if not weakening.is_open(entry):
            continue
        removed = any(finding["kind"] == "removed-file" for finding in entry["findings"])
        items.append({**verify_meta("weakening", f"w{number}", ""), "flow": WEAKENING_FLOW["id"], "phase": "tests",
                      "title": f"Ослаблены тесты: {Path(entry['file']).name}", "claim": f"Тесты ослаблены в {entry['file']}",
                      "risk": "medium", "code": [] if removed else [entry["file"]], "assumptions": [],
                      "evidence": {"level": "none", "refs": []},
                      "weakening": {"file": entry["file"], "lines": weakening.item_lines(entry), "explained": weakening.explained_lines(entry)}})
    block = weakening.explained_block(entries)
    if block:
        items.append({**verify_meta("weakening", "w-auto", ""), "flow": WEAKENING_FLOW["id"], "phase": "tests", "queue": False, "readonly": True,
                      "title": f"Объяснено автоматически: {len(block)}", "claim": "Находки, объяснённые переименованием, переносом, спекой задачи или судьёй",
                      "risk": "low", "code": [], "assumptions": [], "evidence": {"level": "none", "refs": []},
                      "weakening": {"file": "", "lines": [], "explained": block}})
    return items


def weakening_summary(entries):
    explained, unjudged = weakening.explained_count(entries), weakening.unjudged(entries)
    return (f"Что ослабло: файлов {sum(map(weakening.is_open, entries))}"
            + (f" (объяснено автоматически находок: {explained})" if explained else "")
            + (f"; без вердикта судьи находок {unjudged} — агент sayso:weakening-judge, затем sayso weakening … --judge" if unjudged else ""))


def product_items(spec, signed, records):
    """Вопросы продукту: предварительные подписи с вопросом и прежние записи product-questions.yaml; нет записи — open."""
    items = []
    for item, entry, record in approvals.product_questions(spec, signed, records):
        chosen = questions.chosen_text(item, entry) if entry else ""
        items.append({"id": item["id"], "title": approvals.flat(item.get("title")), "summary": approvals.flat(item.get("summary")),
                      "chosen": {"approved": "Верно", "rejected": "Ошибка"}.get(chosen, chosen),
                      "question": approvals.flat(entry.get("question") or record.get("question")), "status": record.get("status", "open"),
                      **({"signature": approvals.product_signature(entry)} if entry else {}),
                      **{key: record[key] for key in ("asked_at", "closed_at", "resolution", "note") if record.get(key)}})
    return items


def convert(spec, journal, locate, head, signed, pinned, lock=None, slots=None, experiment=None, history=None, verify=None, mutations=None, extra_prefixes=(),
            weakened=None, judged=None):
    """`history({id: (вид, хэш)})` — подписанные версии пунктов из истории спеки для карточек переподписи (`signed_versions`)."""
    files = draft_pack.convert(spec, head)
    flow_by_scenario = {claim["id"]: claim["flow"] for claim in files["claims.json"]["items"]}
    spec_order = {item["id"]: number for number, item in enumerate([*spec["decision"], *spec["scenario"], *spec["assumption"]])}
    raw = {item["id"]: item for kind in DRAFT_KINDS for item in spec[kind]}
    known = {amendment.get("id") for amendment in spec["change"].get("amendments") or [] if isinstance(amendment, dict)}
    for name in ("claims.json", "decisions.json", "assumptions.json"):
        files[name]["items"] = [mark_spec(item, signed.get(item["id"])) for item in files[name]["items"]]
    files["assumptions.json"]["items"] = [mark_unverified(item, raw[item["id"]], signed.get(item["id"])) for item in files["assumptions.json"]["items"]]
    resign = {item["id"]: (kind, signed[item["id"]]["hash"]) for name, kind in zip(("claims.json", "decisions.json", "assumptions.json"), DRAFT_KINDS)
              for item in files[name]["items"] if item["section"] in ("resign", "retire") and item["id"] in signed}
    versions = history(resign) if history and resign else {}
    for name, kind in zip(("claims.json", "decisions.json", "assumptions.json"), DRAFT_KINDS):
        for item in files[name]["items"]:
            if kind == "decision" and item["id"] in signed:
                version = versions.get(item["id"])
                old = raw[item["id"]] if item.get("readonly") else version["item"] if version else None
                item["decision_review"] = decision_review(item, raw[item["id"]], spec["scenario"], signed[item["id"]], old)
            if kind == "scenario" and item["section"] == "forks" and (item.get("risk") in ("medium", "low") or raw[item["id"]].get("kind") == "guard"):
                item["group"] = True
            if item["section"] not in ("resign", "retire"):
                continue
            version = versions.get(item["id"])
            if version:
                item["signed_edit"] = resign_edit(kind, version["item"], raw[item["id"]])
            amendment = amendment_after(raw[item["id"]], version["changes"] if version else [], known)
            if amendment:
                item["after_amendment"] = amendment
    tests = pin_items(spec, journal, locate, flow_by_scenario, pinned, signed, mutations, extra_prefixes, judged)
    if lock and lock["tests_locked"]:
        tests = [{**item, "queue": False, "locked": True} if not item.get("readonly") else item for item in tests]
    if slots:
        dimensions, values = slots
        tests = [{**item, "slots": slot_cells(dimensions, values[item["scenario"]])} if item["scenario"] in values else item for item in tests]
    files["claims.json"]["items"] += tests
    if verify:
        for name, extra in zip(("claims.json", "decisions.json", "assumptions.json"), verify):
            files[name]["items"] += extra
        if any(verify):
            files["tour.json"]["flows"].append(dict(VERIFY_FLOW))
    if weakened:
        files["claims.json"]["items"] += weakened
        files["tour.json"]["flows"].append(dict(WEAKENING_FLOW))
    if any(item["section"] == "unverified" for item in files["assumptions.json"]["items"]):
        files["tour.json"]["flows"].append(dict(UNVERIFIED_FLOW))
    mark_branches(spec, signed, files["claims.json"]["items"], files["decisions.json"]["items"])
    items = [item for name in ("claims.json", "decisions.json", "assumptions.json") for item in files[name]["items"]]
    queue_order(items, spec_order, {flow["id"]: number for number, flow in enumerate(files["tour.json"]["flows"])})
    related = related_ids(spec, files["claims.json"]["items"])
    readonly = {item["id"] for item in items if (item.get("readonly") or item["section"] == "unverified") and item["id"] in related}
    for item in items:
        own = related.get(item.get("scenario", item["id"]) if "pin" in item else item["id"])
        if own is not None and "verify" not in item:
            item["related"] = [other for other in own if other in readonly]
        if "decision" in item and item["id"] in signed and item["id"] in raw:
            item["chosen_text"] = questions.chosen_text(raw[item["id"]], signed[item["id"]])
    files["decided.json"] = {"head": head, **decided_summary(spec, items, files["tour.json"]["flows"], signed)}
    if experiment is not None:
        mark_experiment(items, experiment)
    unknown = [str(record["scenario"]) for record in pin_pack.merge_journal(journal) if record["scenario"] not in flow_by_scenario]
    return files, unknown


def locate_test(adapter, root, extras, test, primary=None):
    """Тело теста: модуль с префиксом соседнего репозитория ищется в его worktree без префикса, остальные — в основном."""
    module, suite, name = (str(test.get(key) or "") for key in pin_pack.TEST_KEYS)
    prefix, separator, rest = module.partition("/")
    repo = test.get("repo")
    if separator and prefix in extras:
        return adapter.test_source(extras[prefix], rest, suite, name) if repo in (None, "", prefix) else None
    if repo in extras:
        return adapter.test_source(extras[repo], module, suite, name)
    if repo and primary and repo not in (primary, "primary"):
        return None
    return adapter.test_source(root, module, suite, name)


def extra_text(path, sha):
    return f"{path}@{sha}" if sha else str(path)


def resolved_list(value):
    """Пути через запятую — абсолютными."""
    return ",".join(str(Path(part.strip()).resolve()) for part in (value or "").split(",") if part.strip())


def saved_args(args, head):
    """Аргументы сборки для `sayso rebuild`: пути абсолютные, чтобы пересборка не зависела от каталога запуска."""
    return {"spec": str(Path(args.spec).resolve()), "journal": str(Path(args.journal).resolve()) if args.journal else "",
            "repo": str(config.repo_root(args.repo).resolve()),
            "repo_extra": ",".join(f"{prefix}={extra_text(Path(path).resolve(), sha)}" for prefix, (path, sha) in repo_extras(args.repo_extra).items()),
            "mutations": resolved_list(args.mutations), "weakening": str(Path(args.weakening).resolve()) if args.weakening else "",
            "judge": str(Path(args.judge).resolve()) if args.judge else "",
            "slots": str(Path(args.slots).resolve()) if args.slots else "", "experiment": args.experiment or "",
            "verify": str(Path(args.verify).resolve()) if args.verify else "", "rework_done": args.rework_done,
            "title": args.title, "subtitle": args.subtitle, "out": str(Path(args.out).resolve()),
            "config": str(Path(args.config).resolve()) if args.config else "", "head": head}


def write_task_files(spec_dir, change, root, head, settings):
    """files.yaml в папке задачи пишется в её ветке, а не при архиве: после мержа его читают из любого чекаута одинаковым."""
    if not change.get("base"):
        return "files.yaml задачи не пишется: нет base в change.yaml"
    tests = [test for items in archive.plan(spec_dir, None, {})[0].values() for scenario in items["scenario"] for test in scenario.get("tests") or []]
    try:
        paths = files.task_files(root, change["base"], settings, tests, head, (change.get("repos") or ["primary"])[0])
    except (ValueError, FileNotFoundError, subprocess.CalledProcessError) as error:
        return f"files.yaml задачи не записан: {(getattr(error, 'stderr', None) or str(error)).strip()}"
    files.write(spec_dir, paths)
    return f"files.yaml задачи: файлов {len(paths)}"


def kept_responder(path):
    """Id сессии ответчика `sayso respond` и его выключатель `respond` переживают пересборку пакета."""
    saved = (yaml.safe_load(path.read_text()) if path.exists() else None) or {}
    return {key: saved[key] for key in ("session", "codex_session", "respond_backend", "respond") if saved.get(key) is not None}


def main(argv=None, prog=None):
    parser = argparse.ArgumentParser(prog=prog, description="Один пакет консоли на задачу: развилки и переподписи спеки, «тест про это» по журналу, подписанное — для чтения")
    parser.add_argument("--spec", required=True, help="каталог спеки изменения spec/changes/KO-<n> с approvals.yaml и pins.yaml")
    parser.add_argument("--journal", help="журнал исполнителя journal.yaml; без него — только ссылки из scenarios.yaml")
    parser.add_argument("--repo", required=True, help="worktree с кодом и тестами")
    parser.add_argument("--out", required=True, help="каталог пакета; verdicts.json и пачки в нём не трогаются")
    parser.add_argument("--head", required=True, help="коммит worktree, по которому собран пакет")
    parser.add_argument("--title", required=True, help="название страницы")
    parser.add_argument("--subtitle", default="", help="подзаголовок")
    parser.add_argument("--repo-extra", default="", help="соседние worktree: префикс=путь[@sha] через запятую; префикс — первый сегмент module до «/» и ссылок на код; @sha — коммит, по которому проверяются ссылки")
    parser.add_argument("--mutations", help="результаты мутаций: mutations.json или каталоги с ними через запятую — доказательства для подписи тестов")
    parser.add_argument("--weakening", help="weakening.json от sayso weakening: ослабленные тесты — группой «Что ослабло» во вкладку «Тесты»")
    parser.add_argument("--judge", help="judge.yaml судьи: у high-теста без мутации вердикт «защищает» по текущему телу заменяет пойманную мутацию")
    parser.add_argument("--verify", help="каталог пакета Verify с compare.yaml: остаток сверки — во вкладку «Проверка»")
    parser.add_argument("--slots", help="эксперимент: slots.yaml — dimensions и значения слотов по сценариям для шапки pin-карточки")
    parser.add_argument("--experiment", help="эксперимент читаемости slots:N — тесты по потокам, первые N high-тестов очереди — вариант B")
    parser.add_argument("--rework-done", default="", help="решения через запятую, переделку по которым ведущий принял: D-…,D-…")
    parser.add_argument("--session", help="id сессии Claude Code, которую продолжит ответчик sayso respond; пишется в pack.yaml, пока там нет session")
    parser.add_argument("--codex-session", help="id сессии Codex для ответчика --backend codex; сохраняется отдельно от session")
    config.add_argument(parser)
    args = parser.parse_args(argv)
    root = config.repo_root(args.repo)
    try:
        settings = config.load(args.config, root)
        adapter = adapters.load(settings["test_index"])
    except (ValueError, FileNotFoundError) as error:
        print(error, file=sys.stderr)
        return 1
    head = subprocess.run(["git", "rev-parse", args.head], cwd=root, capture_output=True, text=True, check=True).stdout.strip()
    spec_dir = Path(args.spec)
    print(write_task_files(spec_dir, read_yaml(spec_dir / "change.yaml") or {}, root, head, settings))
    saved = saved_args(args, head)
    inputs = freshness.capture(saved)
    spec = approvals.load_draft(spec_dir)
    spec["groups"] = draft_pack.section_groups(spec_dir / "scenarios.yaml")
    spec["capability_scenarios"] = (effective.items_by_id(spec_dir) or {}).get("scenario")
    approval_entries = read_yaml(spec_dir / "approvals.yaml")
    records = read_yaml(spec_dir / approvals.PRODUCT_FILE)
    signed = {entry["id"]: entry for entry in approvals.clear_answered(approval_entries, records)}
    pinned = {(entry.get("scenario"), *pin_pack.test_key(entry.get("test") or {}).values()): entry for entry in read_yaml(spec_dir / pins.PINS_FILE)}
    lock = test_lock(spec, signed, {item.strip() for item in args.rework_done.split(",") if item.strip()})
    neighbours = repo_extras(args.repo_extra)
    extras = {prefix: config.repo_root(path) for prefix, (path, _) in neighbours.items()}
    experiment = None
    if args.experiment:
        kind, _, count = args.experiment.partition(":")
        if kind != "slots" or not count.isdigit():
            print(f"--experiment {args.experiment}: ожидается slots:N", file=sys.stderr)
            return 1
        experiment = int(count)
    journal = pin_pack.task_journal(spec, args.journal)
    primary = (spec["change"].get("repos") or ["primary"])[0]
    files, unknown = convert(spec, journal,
                             lambda test: locate_test(adapter, root, extras, test, primary), head, signed, pinned, lock,
                             load_slots(args.slots) if args.slots else None, experiment,
                             lambda wanted: signed_versions(root, spec_dir, wanted),
                             verify_items(args.verify, spec) if args.verify and (Path(args.verify) / "compare.yaml").exists() else None,
                             mutation_items(args.mutations) if args.mutations else None, tuple(extras),
                             weakening_items(args.weakening) if args.weakening else None, judge_items(args.judge) if args.judge else None)
    out = Path(args.out)
    coverage = test_coverage.build(spec, journal if args.journal else [], signed, inputs["repositories"], settings["test_index"])
    files[test_coverage.REPORT] = coverage
    for name, data in files.items():
        rounds.write_json(out / name, data)
    rounds.write_json(out / rounds.SCOPE_FILE, draft_pack.scope_of(spec["change"], head))
    products = product_items(spec, signed, {record["id"]: record for record in records})
    rounds.write_json(out / approvals.PRODUCT_PACK, {"head": head, "items": products})
    rounds.write_json(out / approvals.TASK_FILE, {"head": head, "spec": str(spec_dir.resolve()), "journal": saved["journal"],
                                                  "repo_extra": {prefix: extra_text(path, neighbours[prefix][1]) for prefix, path in extras.items()}, **lock})
    sessions = {key: value for key, value in (("session", args.session), ("codex_session", args.codex_session)) if value}
    (out / PACK_ARGS).write_text(yaml.safe_dump({**saved, **sessions, **kept_responder(out / PACK_ARGS)},
                                                allow_unicode=True, sort_keys=False, width=1000))
    items = [item for name in ("claims.json", "decisions.json", "assumptions.json") for item in files[name]["items"]]
    grouped = [item for item in items if item.get("group")]
    queued = [item for item in items if item.get("queue") and not item.get("group")] + grouped[:1]
    summary = {"title": args.title, "subtitle": args.subtitle, "head": head, "branch": "", "total": len(queued), "draft": False, "pin": False, "task": True}
    (out / "pack.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1))
    outputs = [*files, rounds.SCOPE_FILE, approvals.PRODUCT_PACK, approvals.TASK_FILE]
    rounds.write_json(out / freshness.MANIFEST, {**inputs, "outputs": {name: freshness.digest(out / name) for name in outputs}})
    for scenario_id in unknown:
        print(f"Пропущено: {scenario_id}: такого сценария в спеке нет")
    missing = [f"{item['scenario']}: {test['suite']} «{test['name']}»" for item in items if "pin" in item for test in item["pin"]["tests"] if not test["found"]]
    for line in missing:
        print(f"Тест не найден в worktree: {line}")
    sections = {section: sum(1 for item in items if item["section"] == section and not item.get("group") and (item.get("queue") or section == "optional"))
                for section in SECTIONS}
    spec_items = [item for item in items if item["phase"] == "spec"]
    tests = [item for item in items if "pin" in item]
    print(f"Пакет {out}: к подписи {len(queued)} — развилки {sections['forks']}, тесты {sections['tests']}, переподписи {sections['resign']}, "
          f"снятия {sections['retire']}, проверка {sections['verify']}, не проверено {sections['unverified']}")
    print(f"Спека: подписано {sum(1 for item in spec_items if item.get('readonly'))} из {len(spec_items)}; "
          f"тесты: сценариев {len(tests)}, подписано {sum(1 for item in tests if item.get('readonly'))}, не high без подписи {sections['optional']}, "
          f"тестов не найдено {len(missing)}")
    print(test_coverage.summary(coverage, out / test_coverage.REPORT))
    pins_queued = [item for item in items if "pin" in item and not item.get("readonly") and item["section"] == "tests"]
    if pins_queued:
        enough = sum(1 for item in pins_queued if item["evidence_of"]["enough"])
        judged = sum(1 for item in pins_queued if item["evidence_of"]["enough"] and item["evidence_of"].get("judge") == "protects")
        print(f"Тесты к подписи: по доказательствам {enough}{f' (из них по судье {judged})' if judged else ''}, глазами {len(pins_queued) - enough}")
        for_judge = [item["scenario"] for item in pins_queued if item.get("risk") == "high" and not item["pin"].get("mutations")
                     and item["evidence_of"].get("judge") is None]
        if for_judge:
            print(f"Для судьи (high без мутации и без вердикта): {', '.join(for_judge)}")
        pending = [item["scenario"] for item in pins_queued if item.get("risk") == "high" and item["evidence_of"]["mutation"] == "pending"]
        if pending:
            print(f"Мутации не прогонялись (high): {', '.join(pending)} — sayso mutations-plan, sayso mutations, пересборка с --mutations")
    entries = weakening.load(args.weakening) if args.weakening else []
    if entries:
        print(weakening_summary(entries))
    if grouped:
        print(f"Группа среднего и низкого риска одной карточкой: {len(grouped)} {'сценарий' if len(grouped) == 1 else 'сценариев'}")
    if products:
        print(f"Продукту: {sum(1 for item in products if item['status'] != 'closed')} открытых из {len(products)}")
    if lock["tests_locked"]:
        print(f"Подпись тестов закрыта: развилки {', '.join(lock['open_forks']) or 'нет'}; переделки {', '.join(lock['open_reworks']) or 'нет'}")
    if experiment is not None:
        variants = [item.get("variant") for item in items if "variant" in item]
        print(f"Эксперимент slots: вариант B {variants.count('B')}, вариант A {variants.count('A')}, со слотами {sum(1 for item in items if 'slots' in item)}")
    resign = [item["id"] for item in items if item["section"] == "resign"]
    if resign:
        print(f"Переподпись ({len(resign)}): {', '.join(resign)}")
    retire = [item["id"] for item in items if item["section"] == "retire"]
    if retire:
        print(f"Снятие ({len(retire)}): {', '.join(retire)}")
    unverified = [item["id"] for item in items if item["section"] == "unverified"]
    if unverified:
        print(f"Допущения high без проверки ({len(unverified)}): {', '.join(unverified)} — проверь и поставь status: confirmed, "
              "либо владелец примет риск на странице")
    return 0


if __name__ == "__main__":
    sys.exit(main())
