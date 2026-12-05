import argparse
import json
import os
from pathlib import Path
import re
import sys

from sayso import approvals, rebuild, rounds

CHAT_LIMIT = 12
TESTS_ID = "tests"
HEADER_LIMIT = 12
LABEL_WORDS = 3
QUESTION_ID = re.compile(r"^(\S+): ")
OK = {"label": "Верно", "description": "текст пункта верен — подписать"}
BAD = {"label": "Ошибка", "description": "не так; что именно — напиши своим ответом вместо этого варианта"}
EVIDENCE_YES = {"label": "Подписать по доказательствам", "description": "каждому тесту из списка — «тест про это» по доказательствам"}
EVIDENCE_NO = {"label": "Посмотрю на странице", "description": "в чате тесты не подписывать"}
OWN_TEXT = "Своё решение — опишу"
EVIDENCE_VERDICT = {"note": "", "clarify": False, "v": "ok", "choice": "evidence", "choiceText": "по доказательствам"}


def queued(item):
    return bool(item.get("queue")) and not item.get("readonly") and not item.get("locked")


def rated(verdict, item):
    """Оценку уже дали на странице или в чате: пункт ждёт `sayso approve` или ответа агента, а не вопроса."""
    return isinstance(verdict, dict) and verdict.get("v") in ("ok", "bad", "ask") and approvals.verdict_state(verdict, item) != "stale"


def unsupported(item):
    if "verify" in item:
        return item["verify"].get("label") or "сверка"
    if item.get("retired"):
        return "снятие"
    count = len(item.get("options") or [])
    if "decision" in item and not 2 <= count <= 4:
        return f"развилка, вариантов {count}"
    return None


def refusal(meta, found):
    if not meta.get("task"):
        return "не пакет задачи — подпись на странице"
    odd = [f"{item['id']} ({why})" for item in found for why in [unsupported(item)] if why]
    if odd:
        return f"в очереди пункты, которые чатом не подписать: {', '.join(odd)} — подпись на странице"
    if len(found) > CHAT_LIMIT:
        return f"пунктов {len(found)}, порог {CHAT_LIMIT} — подпись на странице"
    return ""


def body(item):
    text = item.get("decision") or item.get("claim") or item.get("assumption") or ""
    evidence = item.get("evidence") if isinstance(item.get("evidence"), str) else ""
    lines = [f"{item['id']}: {approvals.flat(item.get('title'))}", approvals.flat(item.get("summary")), approvals.flat(text),
             f"Контекст: {approvals.flat(item.get('context'))}" if item.get("context") else "",
             f"Основание: {evidence}" if evidence else "", approvals.flat(item.get("stale"))]
    return "\n".join(line for line in lines if line)


def option_choice(option, item):
    title = approvals.flat(option.get("title"))
    words = title.split()
    short = " ".join(words[:LABEL_WORDS]) + ("…" if len(words) > LABEL_WORDS else "")
    label = f"{option.get('id')}: {short}" + (" (рекомендация)" if option.get("id") == item.get("recommendation") else "")
    description = " — ".join(part for part in (title, approvals.flat(option.get("consequence"))) if part)
    return {"label": label, "description": f"реализовано. {description}" if option.get("id") == item.get("implemented") else description}


def decision_options(item):
    """(индекс в options, вариант вопроса): рекомендация первой, индекс — для `opt<n>` оценки, как у страницы."""
    options = item.get("options") or []
    order = sorted(range(len(options)), key=lambda number: options[number].get("id") != item.get("recommendation"))
    return [(number, option_choice(options[number], item)) for number in order]


def question(item):
    options = [option for _, option in decision_options(item)] if "decision" in item else [OK, BAD]
    return {"id": item["id"], "question": body(item), "header": item["id"][:HEADER_LIMIT], "options": options, "multiSelect": False}


def tests_question(pins):
    ids = ", ".join(item.get("scenario") or item["id"] for item in pins)
    return {"id": TESTS_ID, "question": f"{TESTS_ID}: Тесты ({len(pins)}) доказаны мутациями или судьёй: {ids} — подписать по доказательствам?",
            "header": "Тесты", "options": [EVIDENCE_YES, EVIDENCE_NO], "multiSelect": False}


def plan(pack):
    """Открытые для чата пункты пакета и вопросы по ним. Pin-пункты в порог не входят: тесты с достаточными
    доказательствами — одним вопросом, остальные ждут страницы и чату не мешают."""
    pack = Path(pack)
    meta = rounds.read_complete_json(pack / "pack.json") or {}
    verdicts = rounds.read_complete_json(pack / "verdicts.json") or {}
    items = approvals.packed_items(pack)
    waiting = sorted((item for item in items.values() if queued(item) and not rated(verdicts.get(item["id"]), item)),
                     key=lambda item: item.get("order", 0))
    found = [item for item in waiting if "pin" not in item]
    pins = [item for item in waiting if "pin" in item and (item.get("evidence_of") or {}).get("enough")]
    reason = refusal(meta, found)
    questions = [] if reason else [*map(question, found), *([tests_question(pins)] if pins else [])]
    return {"allowed": not reason, "reason": reason or f"пунктов {len(found)}, порог {CHAT_LIMIT}", "count": len(found),
            "tests": len(pins), "questions": questions, "items": items, "pins": pins, "head": meta.get("head", "")}


def facts(pack):
    found = plan(pack)
    return {key: found[key] for key in ("allowed", "reason", "count", "tests")}


def chosen(item, reply):
    """Оценка в формате страницы; свой текст вместо варианта — свой вариант развилки или «Ошибка» с заметкой."""
    if "decision" in item:
        options = item["options"]
        number = next((number for number, option in decision_options(item) if option["label"] == reply), None)
        if number is None:
            return {"note": reply, "clarify": False, "v": "bad", "choice": "own", "choiceText": OWN_TEXT}
        right = options[number].get("id") == (item.get("implemented") or item.get("recommendation"))
        return {"note": "", "clarify": False, "v": "ok" if right else "bad", "choice": f"opt{number}",
                "choiceText": approvals.flat(options[number].get("title"))}
    if reply == OK["label"]:
        return {"note": "", "clarify": False, "v": "ok", "choice": "ok", "choiceText": "Верно"}
    return {"note": "" if reply == BAD["label"] else reply, "clarify": False, "v": "bad", "choice": "bad", "choiceText": "Ошибка"}


def asked_id(text):
    match = QUESTION_ID.match(str(text or ""))
    return match.group(1) if match else None


def same(asked, expected):
    shown = [(option.get("label"), option.get("description")) for option in asked.get("options") or []]
    return asked.get("question") == expected["question"] and shown == [(option["label"], option["description"]) for option in expected["options"]]


def judged(asked, reply, found, current):
    """Причина не записывать ответ или None."""
    if asked.get("multiSelect") or not isinstance(reply, str) or not reply.strip():
        return "нет ответа или выбрано несколько вариантов"
    if not found["allowed"]:
        return f"чат не разрешён: {found['reason']}"
    if current is None:
        return "пункт не ждёт оценки: уже оценён или вне очереди"
    if not same(asked, current):
        return "текст вопроса или варианты не совпадают с пакетом — возьми их заново из `sayso chat questions`"
    return None


def answer(pack, event):
    """Ответы владельца из AskUserQuestion в verdicts.json пакета. Вопросы без id пункта пакета — чужие, их нет в итоге."""
    pack = Path(pack)
    with rounds.round_lock(pack, ".ratings.lock"):
        return _answer(pack, event)


def _answer(pack, event):
    found = plan(pack)
    current = {item["id"]: item for item in found["questions"]}
    response = event.get("tool_response")
    replies = (response.get("answers") if isinstance(response, dict) else None) or {}
    result = {"pack": str(pack), "written": {}, "refused": {}, "texts": {}, "pages": []}
    new = {}
    for asked in (event.get("tool_input") or {}).get("questions") or []:
        item_id = asked_id(asked.get("question"))
        if item_id not in found["items"] and not (item_id == TESTS_ID and item_id in current):
            continue
        reply = replies.get(asked.get("question"))
        why = judged(asked, reply, found, current.get(item_id))
        if why:
            result["refused"][item_id] = why
        elif item_id != TESTS_ID:
            new[item_id] = chosen(found["items"][item_id], reply.strip())
        elif reply == EVIDENCE_YES["label"]:
            new.update({pin["id"]: dict(EVIDENCE_VERDICT) for pin in found["pins"]})
        elif reply == EVIDENCE_NO["label"]:
            result["pages"].append(TESTS_ID)
        else:
            result["texts"][TESTS_ID] = reply.strip()
    if new:
        write(pack, new, found)
    result["written"] = {item_id: verdict["choiceText"] + (f": {verdict['note']}" if verdict["note"] else "") for item_id, verdict in new.items()}
    return result


def write(pack, new, found):
    path = pack / "verdicts.json"
    previous = json.loads(path.read_text()) if path.exists() else {}
    kept = lambda item_id: {"history": previous[item_id]["history"]} if (previous.get(item_id) or {}).get("history") else {}
    verdicts = {**previous, **{item_id: {**verdict, **kept(item_id), "chat": True} for item_id, verdict in new.items()}}
    rounds.write_json(path, approvals.stamp(previous, verdicts, found["items"], found["head"]))


def approve_hint(pack):
    try:
        spec = rebuild.load(pack).get("spec") or "<спека>"
    except FileNotFoundError:
        spec = "<спека>"
    return (f"Дальше: `sayso approve --pack {pack} --draft {spec} --by <владелец>`, затем работай по подписанному. "
            f"«Ошибка» и свой вариант — поправь черновик, пересобери `sayso rebuild {pack}` и спроси снова.")


def answer_text(result):
    lines = []
    if result["written"]:
        lines.append(f"Пакет {result['pack']}: записаны оценки из чата ({len(result['written'])}): "
                     + "; ".join(f"{item_id} → {text}" for item_id, text in result["written"].items()))
    if result["refused"]:
        lines.append(f"Не записано ({len(result['refused'])}): " + "; ".join(f"{item_id} — {why}" for item_id, why in result["refused"].items()))
    if result["pages"]:
        lines.append("Тесты владелец посмотрит на странице: в чате не подписаны")
    for item_id, text in result["texts"].items():
        lines.append(f"{item_id}: владелец ответил своим текстом, ничего не подписано: «{text}»")
    if result["written"]:
        lines.append(approve_hint(result["pack"]))
    return "\n".join(lines)


def find_packs(cwd):
    """Пакеты задач под cwd: зарегистрированные у сервера и лежащие в local/ — как в Stop-хуке."""
    cwd = Path(cwd).resolve()
    home = Path(os.environ.get("REVIEW_PACK_HOME", Path.home() / ".review-pack"))
    registry = rounds.read_complete_json(home / "packs.json") or {}
    registered = [Path(pack.get("inputs", "")) for pack in (registry.values() if isinstance(registry, dict) else []) if isinstance(pack, dict)]
    local = [path.parent for name in ("sayso", "review-pack") for path in sorted((cwd / "local" / name).glob("*/pack.json"))]
    candidates = dict.fromkeys(path.resolve() for path in [*registered, *local])
    return [path for path in candidates if path.is_relative_to(cwd) and (rounds.read_complete_json(path / "pack.json") or {}).get("task")]


def questions_text(found):
    if not found["allowed"]:
        return f"Чат не разрешён: {found['reason']}"
    lines = [f"Чат разрешён: {found['reason']}; вопросов {len(found['questions'])}"]
    for item in found["questions"]:
        lines += ["", item["question"], *[f"  - {option['label']}: {option['description']}" for option in item["options"]]]
    return "\n".join(lines)


def client_questions(questions, client):
    if client == "codex":
        return [{key: value for key, value in question.items() if key != "multiSelect"} for question in questions]
    if client == "codex-async":
        return [{"title": "\n".join([question["question"], *[f"{option['label']}: {option['description']}" for option in question["options"]]]),
                 "options": [option["label"] for option in question["options"]]} for question in questions]
    return questions


def main(argv=None, prog=None):
    parser = argparse.ArgumentParser(prog=prog, description="Подпись владельца в чате: вопросы для клиента и запись ответов его хуком")
    commands = parser.add_subparsers(dest="command", required=True)
    ask = commands.add_parser("questions", help="открытые пункты пакета задачи как вопросы AskUserQuestion; код 1, если чат не разрешён")
    ask.add_argument("--pack", required=True, help="каталог пакета задачи")
    ask.add_argument("--json", action="store_true", help="JSON: allowed, reason, questions")
    ask.add_argument("--client", choices=("claude", "codex", "codex-async"), default="claude", help="формат вопросов клиента")
    reply = commands.add_parser("answer", help="ответ AskUserQuestion из JSON PostToolUse-хука на stdin — в verdicts.json")
    reply.add_argument("--pack", help="каталог пакета; по умолчанию — пакеты задач под cwd из JSON")
    args = parser.parse_args(argv)
    if args.command == "questions":
        found = plan(args.pack)
        shown = {key: found[key] for key in ("allowed", "reason", "questions")}
        shown["questions"] = client_questions(found["questions"], args.client)
        print(json.dumps(shown, ensure_ascii=False, indent=1) if args.json else questions_text(found))
        return 0 if found["allowed"] else 1
    try:
        event = json.load(sys.stdin)
    except json.JSONDecodeError as error:
        print(f"chat answer: на stdin не JSON: {error}", file=sys.stderr)
        return 2
    if not isinstance(event, dict):
        return 0
    packs = [Path(args.pack)] if args.pack else find_packs(event.get("cwd") or os.getcwd())
    texts = [answer_text(answer(pack, event)) for pack in packs]
    text = "\n".join(text for text in texts if text)
    if text:
        print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
