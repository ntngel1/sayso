import argparse
from difflib import SequenceMatcher
import json
from pathlib import Path
import re
import sys

import yaml

from sayso import approvals, effective, rounds, validate

KIND_WORDS = {"new": "новое поведение", "changed": "меняет существующее поведение", "guard": "существующее поведение, обязано сохраниться"}
SOURCE_WORDS = {"jira": "из задачи", "owner": "от владельца", "agent-proposal": "предложение агента", "rebase": "из проверки ребейза"}
PROPOSAL_WORDS = {"keep": "оставить", "change": "изменить формулировку", "split": "разбить"}
ORIGIN_WORDS = {"both": "нашли оба черновика", "a": "нашёл один черновик из двух", "b": "нашёл один черновик из двух"}
VERIFY_WORDS = {"probe-stage": "проба на стенде", "ask-vendor": "вопрос вендору", "docs": "по документации", "deploy": "при выкладке",
                "code": "по коду", "accept-risk": "принять риск"}
GROUP_COMMENT = re.compile(r"^#\s*-*\s*(.*?)\s*-*\s*$")
ITEM_ID = re.compile(r"^-\s+id:\s*(\S+)")
TITLE_LIMIT = 60
VERDICT_WORDS = {"approved": "верно", "rejected": "ошибка"}
SMALL_EDIT_SHARE = 1 / 3
THEN_KEPT_SHARE = 1 / 2
DIFF_CONTEXT = 5
EDIT_FIELDS = {"scenario": [("title", "Название"), ("given", "Дано"), ("when", "Когда"), ("then", "Тогда")],
               "decision": [("title", "Название"), ("question", "Вопрос"), ("options", "Варианты")],
               "assumption": [("title", "Название"), ("assumption", "Допущение")]}


def code_refs(value):
    """Ссылки черновика: список или строка через «;», строки через запятую — `path:1-5,9` → `path:1-5`, `path:9`."""
    raw = value if isinstance(value, list) else str(value or "").split(";")
    refs = []
    for entry in raw:
        path, _, lines = str(entry).strip().partition(":")
        if path:
            refs += [f"{path}:{part.strip()}" for part in lines.split(",") if part.strip()] if lines else [path]
    return refs


def summary_of(item):
    """Одно предложение для человека поверх полного текста; в хэш подписи не входит."""
    return {"summary": approvals.flat(item["summary"])} if item.get("summary") else {}


def unique(values):
    return list(dict.fromkeys(values))


def section_groups(path):
    """Группа сценария — последний комментарий верхнего уровня перед ним в scenarios.yaml."""
    groups, current = {}, None
    if not path.exists():
        return groups
    for line in path.read_text().split("\n"):
        comment, item = GROUP_COMMENT.match(line), ITEM_ID.match(line)
        if comment and comment.group(1):
            current = comment.group(1)
        elif item and current:
            groups[item.group(1)] = current
    return groups


def sentence(text):
    text = approvals.flat(text)
    return text if text.endswith((".", "?", "!")) else f"{text}."


def short_title(text):
    first = re.split(r"[.,;:(]", approvals.flat(text), maxsplit=1)[0]
    if len(first) <= TITLE_LIMIT:
        return first
    return first[:TITLE_LIMIT].rsplit(" ", 1)[0]


def option_item(option, recommendation, implemented=None):
    """Вариант на карточке: короткий текст, последствие отдельной строкой и пометка реализованного или рекомендованного."""
    marked, mark = (implemented, "реализовано") if implemented else (recommendation, "рекомендовано")
    return {"id": option.get("id"), "title": approvals.flat(option.get("text")), "consequence": approvals.flat(option.get("consequence")),
            **({"mark": mark} if option.get("id") == marked else {}), **({"rewrites": list(option["rewrites"])} if option.get("rewrites") is not None else {})}


def test_names(scenario):
    return [test.get("name") if isinstance(test, dict) else str(test) for test in scenario.get("tests") or []]


def scenario_note(scenario, by_id):
    parts = [KIND_WORDS.get(scenario.get("kind"), scenario.get("kind") or ""), SOURCE_WORDS.get(scenario.get("source"), scenario.get("source") or "")]
    if scenario.get("rebase"):
        rebase = scenario["rebase"]
        parts.append(f"ребейз: {PROPOSAL_WORDS.get(rebase.get('proposal'), rebase.get('proposal'))}, {approvals.flat(rebase.get('why'))}")
    if scenario.get("origin"):
        parts.append(ORIGIN_WORDS.get(scenario["origin"], f"происхождение: {scenario['origin']}"))
    if scenario.get("repo"):
        parts.append(f"репозиторий: {scenario['repo']}")
    if scenario.get("negative_of"):
        positive = by_id.get(scenario["negative_of"], {})
        parts.append(f"отказ для {scenario['negative_of']}" + (f" «{positive['title']}»" if positive.get("title") else ""))
    if scenario.get("decisions"):
        parts.append(f"решения: {', '.join(scenario['decisions'])}")
    tests = test_names(scenario)
    if tests:
        parts.append(f"существующие тесты: {'; '.join(tests)}")
    text = "; ".join(part for part in parts if part)
    return text[:1].upper() + text[1:] + "."


def titled(item_id, by_id):
    title = by_id.get(item_id, {}).get("title")
    return f"{item_id} «{title}»" if title else item_id


def scenario_facts(scenario, by_id, negatives):
    """Факты сценария строками таблицы; `refs` — id пунктов, которые страница делает ссылками."""
    origin = ORIGIN_WORDS.get(scenario.get("origin"), scenario.get("origin") or "")
    rebase = scenario.get("rebase") or {}
    tests = test_names(scenario)
    pair, pair_refs = "", []
    if scenario.get("negative_of"):
        pair, pair_refs = f"негативный сценарий к {titled(scenario['negative_of'], by_id)}", [scenario["negative_of"]]
    elif negatives:
        pair, pair_refs = f"негативные сценарии: {' · '.join(titled(n, by_id) for n in negatives)}", negatives
    rows = [
        ("Вид", KIND_WORDS.get(scenario.get("kind"), scenario.get("kind") or ""), []),
        ("Источник", " · ".join(part for part in (SOURCE_WORDS.get(scenario.get("source"), scenario.get("source") or ""), origin) if part), []),
        ("Пара", pair, pair_refs),
        ("Развилки", " · ".join(scenario.get("decisions") or []), list(scenario.get("decisions") or [])),
        ("Ребейз", " — ".join(part for part in (PROPOSAL_WORDS.get(rebase.get("proposal"), rebase.get("proposal") or ""), approvals.flat(rebase.get("why"))) if part), []),
        ("Тесты", "; ".join(tests), []),
    ]
    return [{"label": label, "text": text, **({"refs": refs} if refs else {})} for label, text, refs in rows if text]


def field_text(item, key):
    if key == "options":
        return " ".join(f"{option.get('id')}: {approvals.flat(option.get('text'))} — {approvals.flat(option.get('consequence'))};"
                        for option in item.get("options") or [])
    return approvals.flat(item.get(key))


def word_ops(old, new):
    """Дифф по словам: `[["=", текст] | ["-", текст] | ["+", текст]]`, длинные общие куски свёрнуты до ±5 слов."""
    a, b = old.split(), new.split()
    opcodes = SequenceMatcher(a=a, b=b, autojunk=False).get_opcodes()
    ops = []
    for number, (tag, i1, i2, j1, j2) in enumerate(opcodes):
        if tag == "equal":
            words = a[i1:i2]
            head = words[:DIFF_CONTEXT] if number else []
            tail = words[-DIFF_CONTEXT:] if number < len(opcodes) - 1 else []
            if len(words) > len(head) + len(tail) + 2:
                words = [*head, "…", *tail]
            ops.append(["=", " ".join(words)])
            continue
        ops += [["-", " ".join(a[i1:i2])]] if i2 > i1 else []
        ops += [["+", " ".join(b[j1:j2])]] if j2 > j1 else []
    return ops


def edit_summary(kind, signed, current):
    """Мелкая правка — изменено не больше трети слов по всем полям, а «Тогда» у сценария не переписано целиком."""
    fields, changed, total = [], 0, 0
    for key, label in EDIT_FIELDS[kind]:
        old, new = signed.get(key, ""), field_text(current, key)
        matcher = SequenceMatcher(a=old.split(), b=new.split(), autojunk=False)
        kept = sum(block.size for block in matcher.get_matching_blocks())
        changed += len(old.split()) + len(new.split()) - 2 * kept
        total += len(old.split()) + len(new.split())
        if key == "then" and old != new and kept <= THEN_KEPT_SHARE * max(len(old.split()), len(new.split())):
            total = -1
        fields.append({"key": key, "label": label, "ops": word_ops(old, new) if old != new else None, "signed": old})
    small = total > 0 and changed <= SMALL_EDIT_SHARE * total
    return {"small": small, "fields": fields}


def replaced_of(scenario, capability):
    """Замещаемый сценарий capability и пословный дифф до нового текста — в формате `signed_edit`."""
    old = capability.get(scenario["replaces"])
    if old is None:
        return {"id": scenario["replaces"], "missing": True}
    signed = {key: field_text(old, key) for key, _ in EDIT_FIELDS["scenario"]}
    return {"id": scenario["replaces"], **signed, "fields": edit_summary("scenario", signed, scenario)["fields"]}


def signature_text(entry):
    if entry.get("retired"):
        return "снятие подтверждено"
    if "chosen" in entry:
        return f"свой вариант: {approvals.flat(entry.get('own'))}" if entry["chosen"] == "own" else f"вариант {entry['chosen']}"
    if entry.get("chosen_via") == "group":
        return "текущее поведение сохраняется"
    if entry.get("accept_risk"):
        return "риск принят"
    return VERDICT_WORDS.get(entry.get("verdict"), entry.get("verdict") or "")


def signed_as(entry):
    return f"текст изменился после подписи: было «{signature_text(entry)}», {entry.get('by')} {entry.get('at')}"


def unsigned_only(items, signed):
    """Пункты без подписи и с подписью по прежнему тексту; у вторых — чем были подписаны."""
    kept = []
    for item in items:
        entry = signed.get(item["id"])
        if entry and entry.get("hash") == item["hash"]:
            continue
        kept.append({**item, "stale": signed_as(entry)} if entry else item)
    return kept


def only_packed(claims, decisions, packed):
    for item in [*claims, *decisions]:
        for fact in item.get("facts", []):
            if "refs" in fact:
                fact["refs"] = [ref for ref in fact["refs"] if ref in packed]
        for key in ("claims", "assumptions"):
            if key in item:
                item[key] = [ref for ref in item[key] if ref in packed]
        for option in item.get("options") or []:
            if "rewrites" in option:
                option["rewrites"] = [ref for ref in option["rewrites"] if ref in packed]


def flows_of(scenarios, groups, default_repo):
    """Потоки — по разделам scenarios.yaml; без разделов — по репозиторию и виду сценария."""
    names = {}
    for scenario in scenarios:
        names[scenario["id"]] = groups.get(scenario["id"]) or f"{scenario.get('repo') or default_repo} · {KIND_WORDS.get(scenario.get('kind'), scenario.get('kind'))}"
    ids = {name: f"f{number}" for number, name in enumerate(unique(names.values()), 1)}
    return {scenario_id: ids[name] for scenario_id, name in names.items()}, [{"id": flow_id, "title": name} for name, flow_id in ids.items()]


def convert(draft, head, signed=None):
    """`signed` — подписи approvals.yaml по id: в пакет попадают только пункты без действующей подписи."""
    scenarios, decisions, assumptions = draft["scenario"], draft["decision"], draft["assumption"]
    by_id = {item["id"]: item for item in [*scenarios, *decisions, *assumptions]}
    assumption_code = {item["id"]: code_refs(item.get("code")) for item in assumptions}
    decision_assumptions = {item["id"]: list(item.get("assumptions") or []) for item in decisions}
    repos = draft["change"].get("repos") or ["online"]
    flow_by_scenario, flows = flows_of(scenarios, draft.get("groups", {}), repos[0])

    negatives = {}
    for scenario in scenarios:
        if scenario.get("negative_of"):
            negatives.setdefault(scenario["negative_of"], []).append(scenario["id"])

    claims = []
    for scenario in scenarios:
        linked = unique(a for d in scenario.get("decisions") or [] for a in decision_assumptions.get(d, []))
        code = unique([*code_refs(scenario.get("code")), *[ref for a in linked for ref in assumption_code.get(a, [])]])
        claims.append({
            "id": scenario["id"], "title": scenario.get("title"), "flow": flow_by_scenario[scenario["id"]],
            "claim": f"Дано {approvals.flat(scenario.get('given'))} / Когда {approvals.flat(scenario.get('when'))} / Тогда {approvals.flat(scenario.get('then'))}",
            **{key: approvals.flat(scenario.get(key)) for key in ("given", "when", "then")},
            "code": code, "evidence": {"level": "none", "refs": []}, "risk": scenario.get("risk"),
            "assumptions": linked, "decisions": list(scenario.get("decisions") or []), "note": scenario_note(scenario, by_id), **summary_of(scenario),
            "facts": scenario_facts(scenario, by_id, negatives.get(scenario["id"], [])),
            **({"guard": {"tests": test_names(scenario)}} if scenario.get("kind") == "guard" else {}),
            **({"replaced": replaced_of(scenario, draft.get("capability_scenarios") or {})} if scenario.get("replaces") else {}),
            **({"retired": approvals.retired_of(scenario)} if approvals.retired_of(scenario) else {}),
            "hash": approvals.item_hash("scenario", scenario)})

    decision_items = []
    for decision in decisions:
        options = {option.get("id"): option for option in decision.get("options") or []}
        recommended = options.get(decision.get("recommendation"), {})
        text = sentence(decision.get("question"))
        if decision.get("recommendation") is None:
            text += " Рекомендации нет."
        decision_items.append({
            "id": decision["id"], "title": decision.get("title"), "decision": text, **summary_of(decision),
            "options": [option_item(option, decision.get("recommendation"), decision.get("implemented")) for option in decision.get("options") or []],
            **({"context": approvals.flat(decision["context"])} if decision.get("context") else {}),
            "recommendation": decision.get("recommendation"), "raised": decision.get("raised") or "spec",
            "blocking": bool(decision.get("blocking")),
            **{key: decision[key] for key in ("cause", "origin", "implemented", "from") if decision.get(key)},
            "alternatives": [f"{approvals.flat(option.get('text'))} — {approvals.flat(option.get('consequence'))}" for option in approvals.alternatives(decision)],
            "consequence": approvals.flat(recommended.get("consequence")), "source": "agent",
            "claims": list(decision.get("scenarios") or []), "assumptions": list(decision.get("assumptions") or []),
            **({"facts": [{"label": "Сценарии", "text": " · ".join(titled(s, by_id) for s in decision["scenarios"]), "refs": list(decision["scenarios"])}]}
               if decision.get("scenarios") else {}),
            "code": unique([*code_refs(decision.get("code")), *[ref for a in decision.get("assumptions") or [] for ref in assumption_code.get(a, [])]]),
            "hash": approvals.item_hash("decision", decision)})

    assumption_items = []
    for assumption in assumptions:
        verify = assumption.get("verify_by")
        evidence = approvals.flat(assumption.get("evidence"))
        if verify:
            evidence = f"{evidence}. " if evidence else ""
            evidence += f"Как проверить до кода: {VERIFY_WORDS.get(verify, verify)}"
        probe = assumption.get("probe")
        assumption_items.append({
            **{key: value for key, value in assumption.items() if key not in ("code", "probe", "evidence")},
            "title": assumption.get("title") or short_title(assumption.get("assumption")), **summary_of(assumption),
            "assumption": approvals.flat(assumption.get("assumption")), "code": code_refs(assumption.get("code")),
            "verification_outcome": approvals.assumption_outcome(assumption, approvals.current_signature(signed or {}, "assumption", assumption)),
            "evidence": evidence, "probe": probe if isinstance(probe, dict) else {"query": approvals.flat(probe), "result": ""},
            **({"retired": approvals.retired_of(assumption)} if approvals.retired_of(assumption) else {}),
            "hash": approvals.item_hash("assumption", assumption)})

    if signed is not None:
        claims, decision_items, assumption_items = (unsigned_only(items, signed) for items in (claims, decision_items, assumption_items))
        only_packed(claims, decision_items, {item["id"] for item in [*claims, *decision_items, *assumption_items]})
        flows = [flow for flow in flows if any(claim["flow"] == flow["id"] for claim in claims)]
    for flow in flows:
        flow["files"] = unique(ref for claim in claims if claim["flow"] == flow["id"] for ref in claim["code"])
    tour = {"head": head, "flows": flows, "mechanical": [], "uncovered": []}
    return {"tour.json": tour, "claims.json": {"head": head, "items": claims},
            "decisions.json": {"head": head, "items": decision_items}, "assumptions.json": {"head": head, "items": assumption_items}}


def mark_branches(draft, signed, claims):
    """`requires` как в черновике, `exclusive_with` взаимно; состояние ветви — только у сценариев вне очереди."""
    exclusive = approvals.exclusive_pairs(draft["scenario"])
    states = approvals.branch_states(draft, signed, exclusive)
    requires = {scenario["id"]: scenario.get("requires") for scenario in draft["scenario"]}
    for claim in claims:
        claim.update({"requires": requires[claim["id"]], "exclusive_with": exclusive.get(claim["id"], [])})
        if claim["id"] in states:
            claim["queue_state"], claim["queue_reason"] = states[claim["id"]]


def scope_of(change, head):
    """Рамки для страницы: пункты non_goals по индексу и поправка, которая пункт сняла. Даты YAML — строками."""
    amendments = json.loads(json.dumps(change.get("amendments") or [], ensure_ascii=False, default=str))
    removed = {}
    for amendment in (entry for entry in amendments if isinstance(entry, dict)):
        for index in validate.listed(amendment.get("removes_non_goals")):
            removed.setdefault(index, amendment.get("id"))
    return {"head": head, "amendments": amendments,
            "non_goals": [{"index": index, "text": approvals.flat(text), "amendment": removed.get(index)}
                          for index, text in enumerate(change.get("non_goals") or [])]}


def main(argv=None, prog=None):
    parser = argparse.ArgumentParser(prog=prog, description="Черновик спеки в пакет консоли: сценарии — утверждения, развилки — решения")
    parser.add_argument("--draft", required=True, help="каталог черновика: change.yaml, scenarios.yaml, decisions.yaml, assumptions.yaml")
    parser.add_argument("--out", required=True, help="каталог пакета")
    parser.add_argument("--head", required=True, help="коммит, по которому даны ссылки на код")
    parser.add_argument("--title", help="название страницы; по умолчанию «Черновик спеки <задача>»")
    parser.add_argument("--subtitle", help="подзаголовок; по умолчанию цель из change.yaml")
    parser.add_argument("--unsigned", action="store_true",
                        help="только пункты без подписи в approvals.yaml черновика или подписанные по прежнему тексту")
    parser.add_argument("--force", action="store_true", help="собрать пакет, даже если проверка черновика нашла ошибки")
    args = parser.parse_args(argv)
    report = validate.check_draft(args.draft, args.out)
    if report.errors or report.warnings:
        print(report.text())
    if report.errors and not args.force:
        print("Пакет не собран: исправь черновик (sayso validate draft) или запусти с --force, понимая, что подпишутся противоречия")
        return 1
    draft = approvals.load_draft(args.draft)
    path = Path(args.draft) / "approvals.yaml"
    signed = {entry.get("id"): entry for entry in (yaml.safe_load(path.read_text()) or [] if path.exists() else [])}
    draft["groups"] = section_groups(Path(args.draft) / "scenarios.yaml")
    draft["capability_scenarios"] = (effective.items_by_id(args.draft) or {}).get("scenario")
    out = Path(args.out)
    files = convert(draft, args.head, signed if args.unsigned else None)
    mark_branches(draft, signed, files["claims.json"]["items"])
    change = draft["change"]
    files[rounds.SCOPE_FILE] = scope_of(change, args.head)
    for name, data in files.items():
        rounds.write_json(out / name, data)
    title = args.title or f"Черновик спеки {change.get('task', '')}".strip()
    total = sum(len(files[name]["items"]) for name in ("claims.json", "decisions.json", "assumptions.json"))
    summary = {"title": title, "subtitle": args.subtitle if args.subtitle is not None else approvals.flat(change.get("goal")),
               "head": args.head, "branch": "", "total": total, "draft": True}
    (out / "pack.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1))
    print(f"Пакет {out}: сценариев {len(files['claims.json']['items'])}, решений {len(files['decisions.json']['items'])}, "
          f"допущений {len(files['assumptions.json']['items'])}, потоков {len(files['tour.json']['flows'])}")
    if args.unsigned:
        items = [item for name in ("claims.json", "decisions.json", "assumptions.json") for item in files[name]["items"]]
        stale = [item["id"] for item in items if item.get("stale")]
        print(f"Без подписи ({len(items) - len(stale)}): {', '.join(item['id'] for item in items if not item.get('stale')) or 'нет'}")
        print(f"Подпись по прежнему тексту ({len(stale)}): {', '.join(stale) or 'нет'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
