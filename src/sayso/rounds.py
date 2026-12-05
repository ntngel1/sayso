import argparse
from contextlib import contextmanager
import fcntl
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import signal
import sys
import threading
import time
import uuid

STATUSES = {"fixed", "answered", "disagree", "needs-owner"}
OWNER_STATUSES = {"disagree", "needs-owner"}
CLAIM_TTL_SECONDS = 2 * 3600
REQUEST = re.compile(r"^(\d+)-request\.json$")
OWN_ROUNDS = {"question", "amendment", "implement"}
IMPLEMENT = "implement"
SCOPE_FILE = "scope.json"
LISTENING = "listening.json"
LISTEN_BEAT = 3
# сессия может подвиснуть на секунды под нагрузкой: порог с запасом к периоду обновления
LISTEN_FRESH = 30
WAIT_HINT = 86400
KIND_WORDS = {"question": "вопрос с карточки", "amendment": "поправка рамок", IMPLEMENT: "работа по подписанному"}


def rounds_dir(inputs):
    return Path(inputs) / "rounds"


@contextmanager
def round_lock(inputs, name=".lock"):
    folder = rounds_dir(inputs)
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / name).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1))
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def read_complete_json(path):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def load_rounds(inputs):
    folder = rounds_dir(inputs)
    if not folder.is_dir():
        return []
    rounds = []
    for path in folder.iterdir():
        match = REQUEST.match(path.name)
        if not match:
            continue
        number = int(match.group(1))
        rounds.append({"round": number,
                       "request": json.loads(path.read_text()),
                       "response": read_complete_json(folder / f"{number}-response.json"),
                       "claim": read_complete_json(folder / f"{number}-claim.json")})
    return sorted(rounds, key=lambda item: item["round"])


def open_rounds(inputs):
    return [item for item in load_rounds(inputs) if item["response"] is None]


def pending_round(inputs):
    """Пачка замечаний без ответа; вопросы с карточек и поправки рамок — отдельные раунды и пачку не держат."""
    return next((item for item in open_rounds(inputs) if item["request"].get("kind") not in OWN_ROUNDS), None)


def create_round(inputs, items, head, confirmed=None, kind=None, note="", then_implement=None, after=None, submission=None):
    """`kind: question` — вопрос с карточки, `kind: amendment` — снятие пункта рамок: уходят сразу отдельным раундом,
    даже если пачка или другие вопросы ещё без ответа. `kind: implement` — «работай» по подписанному, без пунктов, с
    необязательной `note` владельца; уходит, только когда ни один раунд не ждёт ответа: агент меняет код и пакет.
    `then_implement` пачки — после её ответа сервер сам заведёт раунд implement с `after` — номером пачки."""
    with round_lock(inputs):
        return _create_round(inputs, items, head, confirmed, kind, note, then_implement, after, submission)


def _create_round(inputs, items, head, confirmed=None, kind=None, note="", then_implement=None, after=None, submission=None):
    if submission:
        for item in load_rounds(inputs):
            if item["request"].get("submission") == submission:
                return item["round"]
    if kind == IMPLEMENT:
        busy = next(iter(open_rounds(inputs)), None)
        if busy:
            raise ValueError(f"идёт раунд {busy['round']}")
    elif kind not in OWN_ROUNDS and pending_round(inputs):
        raise ValueError("предыдущая пачка ещё без ответа")
    elif not items and not confirmed:
        raise ValueError("пачка пустая")
    number = max((item["round"] for item in load_rounds(inputs)), default=0) + 1
    request = {"round": number, "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "head": head, "items": items, "confirmed": confirmed or [], **({"kind": kind} if kind else {}),
               **({"note": note} if kind == IMPLEMENT else {}),
               **({"then_implement": then_implement} if then_implement is not None else {}),
               **({"after": after} if after is not None else {}), **({"submission": submission} if submission else {})}
    write_json(rounds_dir(inputs) / f"{number}-request.json", request)
    return number


def chain_implement(inputs):
    """Раунд implement после последней пачки с `then_implement`, когда на неё пришёл ответ и ни один раунд не ждёт ответа.
    Если в ответе есть пункты, которые владелец решает сам, работа не стартует. Возвращает (номер пачки, номер раунда)."""
    with round_lock(inputs):
        history = load_rounds(inputs)
        asked = [item for item in history if item["request"].get("then_implement") is not None]
        if not asked or any(item["response"] is None for item in history):
            return None
        batch = asked[-1]
        # ручной «Запустить работу» после пачки уже сделал то, что просила галочка
        if any(item["request"].get("kind") == IMPLEMENT and item["round"] > batch["round"] for item in history):
            return None
        if any(answer.get("status") in OWNER_STATUSES for answer in batch["response"].get("items") or []):
            return None
        head = (read_complete_json(Path(inputs) / "pack.json") or {}).get("head", "")
        note = (batch["request"]["then_implement"] or {}).get("note", "")
        return batch["round"], _create_round(inputs, [], head, kind=IMPLEMENT, note=note, after=batch["round"])


def claim_live(claim, now=None):
    if not claim:
        return False
    now = time.time() if now is None else now
    return now < claim.get("expires_at", claim.get("ts", now) + CLAIM_TTL_SECONDS)


def _write_claim(inputs, number, by, now, ttl, pid=None):
    claim = {"id": uuid.uuid4().hex, "by": by, "claimed_at": datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds"),
             "ts": now, "expires_at": now + ttl, **({"pid": pid} if pid is not None else {})}
    write_json(rounds_dir(inputs) / f"{number}-claim.json", claim)
    return claim


def claim_round(inputs, number, by, now=None):
    with round_lock(inputs):
        now = time.time() if now is None else now
        path = rounds_dir(inputs) / f"{number}-claim.json"
        current = read_complete_json(path)
        if claim_live(current, now):
            return False
        _write_claim(inputs, number, by, now, CLAIM_TTL_SECONDS)
        return True


def release_round(inputs, number, expected=None):
    with round_lock(inputs):
        path = rounds_dir(inputs) / f"{number}-claim.json"
        if expected is not None and read_complete_json(path) != expected:
            return False
        path.unlink(missing_ok=True)
        return True


def take_round(inputs, by, skip=None, ttl=None, pid=None):
    """Первый открытый раунд без живого захвата, кроме `skip`: так раунды берут и ответчик, и сессия в `pending`."""
    if not rounds_dir(inputs).is_dir():
        return None
    with round_lock(inputs):
        now = time.time()
        for item in open_rounds(inputs):
            number = item["round"]
            if number == skip or claim_live(item["claim"], now):
                continue
            claim = _write_claim(inputs, number, by, now, ttl(number) if ttl else CLAIM_TTL_SECONDS, pid)
            return {**item, "claim": claim}
    return None


def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def listen(inputs, by, started, now=None):
    now = time.time() if now is None else now
    write_json(Path(inputs) / LISTENING, {"by": by, "pid": os.getpid(), "session": os.environ.get("CODEX_THREAD_ID") or os.environ.get("CLAUDE_CODE_SESSION_ID", ""),
                                          "since": started, "at": datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds"), "ts": now})


def unlisten(inputs):
    path = Path(inputs) / LISTENING
    if (read_complete_json(path) or {}).get("pid") == os.getpid():
        path.unlink(missing_ok=True)


def listener(inputs, now=None):
    """Сессия, которая сейчас ждёт раунды пакета в `pending --wait`; устаревший признак или мёртвый pid — никто не ждёт."""
    now = time.time() if now is None else now
    found = read_complete_json(Path(inputs) / LISTENING)
    if not isinstance(found, dict) or now - found.get("ts", 0) > LISTEN_FRESH or not found.get("pid") or not pid_alive(found["pid"]):
        return None
    return {key: found.get(key) for key in ("by", "session", "since", "at")}


def round_text(inputs, item):
    number, kind = item["round"], item["request"].get("kind")
    section = "Работа по подписанному" if kind == IMPLEMENT else "Работа по пачкам"
    return (f"Раунд {number} · {KIND_WORDS.get(kind, 'пачка замечаний')}: {rounds_dir(inputs) / f'{number}-request.json'}\n"
            f"Разбери по скиллу review-pack (раздел «{section}»), ответь rounds/{number}-response.json, проверь "
            f"`sayso rounds check --inputs {inputs} --round {number}` и снова запусти ожидание.")


def wait_round(inputs, by, wait):
    """Ждёт и захватывает открытый раунд; пока ждёт, держит `listening.json`: ответчик пакет не трогает, страница видит сессию."""
    deadline, started, reported = time.monotonic() + wait, datetime.now(timezone.utc).isoformat(timespec="seconds"), None
    stop = lambda *_: sys.exit(1)
    previous = signal.signal(signal.SIGTERM, stop) if threading.current_thread() is threading.main_thread() else None
    try:
        while True:
            taken = take_round(inputs, by)
            if taken:
                print(round_text(inputs, taken))
                return 0
            waiting = open_rounds(inputs)
            found = waiting[0] if waiting else None
            if found and reported != found["round"]:
                claim = found["claim"] or {}
                print(f"Раунд {found['round']} уже разбирает {claim.get('by', 'другая сессия')} с {claim.get('claimed_at', '?')}; "
                      f"если та сессия не работает — sayso rounds release --round {found['round']}", flush=True)
                reported = found["round"]
            if time.monotonic() >= deadline:
                return 1
            listen(inputs, by, started)
            time.sleep(LISTEN_BEAT)
    finally:
        unlisten(inputs)
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)


PACK_ITEMS = ("claims.json", "decisions.json", "assumptions.json")
ACTIONS = {"choose", "open", "amend"}
LETTER_LINE = re.compile(r"^\s*[a-zа-я]\)\s", re.IGNORECASE)
NUMBER_LINE = re.compile(r"^\s*\d+\.\s")


def pack_items(inputs):
    items = {}
    for name in PACK_ITEMS:
        data = read_complete_json(Path(inputs) / name) or {}
        items.update({item["id"]: item for item in (data.get("items", []) if isinstance(data, dict) else data)})
    return items


def pack_scope(inputs):
    return read_complete_json(Path(inputs) / SCOPE_FILE)


def check_actions(item, items, scope=None):
    """Действия ответа: `open` — пункт есть в пакете, `choose` — ещё и вариант есть среди вариантов развилки,
    `amend` — пункт с таким индексом есть в рамках пакета (`scope` — scope.json)."""
    problems = []
    for action in item.get("actions") or []:
        target = items.get(action.get("id"))
        if action.get("kind") not in ACTIONS:
            problems.append(f"{item['id']}: действие {action.get('kind')!r}, ожидается одно из {sorted(ACTIONS)}")
        elif action["kind"] == "amend":
            if action.get("index") not in {entry.get("index") for entry in (scope or {}).get("non_goals") or []}:
                problems.append(f"{item['id']}: действие amend на пункт рамок {action.get('index')!r}, а такого в scope.json пакета нет")
        elif target is None:
            problems.append(f"{item['id']}: действие на {action.get('id')}, а такого пункта в пакете нет")
        elif action["kind"] == "choose" and action.get("choice") not in {option.get("id") for option in target.get("options") or []}:
            problems.append(f"{item['id']}: в {action['id']} нет варианта {action.get('choice')!r}")
    return problems


RECHOOSE = re.compile(r"(выбер|выбр|перевыб)\w*.*заново|заново.*(выбер|выбр|перевыб)", re.IGNORECASE)
DECISION_ID = re.compile(r"\bD-\d+-R?\d+\b")
SENTENCE_END = re.compile(r"[.!?](?=\s|$)|\n")


def rechoose_problems(where, text, actions, items):
    """Просьба словами выбрать заново подписанную развилку оставляет владельца искать её самому: к ответу на пункт
    прикладывается действие. Развилка должна стоять в том же предложении, что и просьба: ответ называет и другие развилки.
    `note` раунда implement действий не несёт и не проверяется."""
    offered = {action.get("id") for action in actions or []}
    asked = [item_id for sentence in SENTENCE_END.split(str(text or "")) if RECHOOSE.search(sentence) for item_id in DECISION_ID.findall(sentence)]
    signed = [item_id for item_id in dict.fromkeys(asked)
              if (items.get(item_id) or {}).get("readonly") and "options" in items[item_id] and item_id not in offered]
    return [f"{where}: просит словами выбрать заново подписанную {item_id} — приложи действие choose или open на неё либо перепиши развилку"
            for item_id in signed]


def check_response(request, response, items=None, scope=None):
    """`items` — пункты пакета для проверки действий ответа; без них действия не проверяются. `scope` — рамки для `amend`."""
    problems = []
    asked = [item["id"] for item in request.get("items", [])]
    answered = {}
    for item in response.get("items", []):
        if item.get("id") not in asked:
            problems.append(f"{item.get('id')}: этого пункта нет в пачке")
            continue
        if item.get("status") not in STATUSES:
            problems.append(f"{item['id']}: статус {item.get('status')!r}, ожидается один из {sorted(STATUSES)}")
        if not str(item.get("text", "")).strip():
            problems.append(f"{item['id']}: пустой ответ")
        if item.get("status") == "fixed" and not item.get("commits"):
            problems.append(f"{item['id']}: исправлено, но не указан коммит")
        if items is not None:
            problems += check_actions(item, items, scope) + rechoose_problems(item["id"], item.get("text"), item.get("actions"), items)
        answered[item["id"]] = item
    problems += [f"{item_id}: нет ответа" for item_id in asked if item_id not in answered]
    if request.get("kind") == IMPLEMENT and not str(response.get("note", "")).strip():
        problems.append("раунд implement: нет note — отчёта о сделанном и оставшемся")
    return problems


def lists_options(text):
    text = str(text or "")
    lowered, lines = text.lower(), text.splitlines()
    lettered = sum(1 for line in lines if LETTER_LINE.match(line))
    return ("по рекомендациям" in lowered or lettered >= 2
            or "рекоменд" in lowered and any(LETTER_LINE.match(line) or NUMBER_LINE.match(line) for line in lines))


def response_warnings(response):
    """Варианты выбора, перечисленные текстом, не попадают в approvals.yaml — им место в развилках с действием open."""
    return [f"{item.get('id')}: ответ перечисляет варианты текстом — заведи развилки и приложи действия open"
            for item in response.get("items", [])
            if item.get("status") in ("needs-owner", "answered") and lists_options(item.get("text"))
            and not any(action.get("kind") == "open" and str(action.get("id", "")).startswith("D-") for action in item.get("actions") or [])]


def unproven_tests(inputs):
    """Тесты `high`-сценариев в очереди подписи без доказательства: мутация описана в журнале, но не прогонялась,
    либо нет ни мутации, ни вердикта судьи. Без него владельцу остаётся читать каждый тест глазами."""
    queued = [item for item in pack_items(inputs).values()
              if "pin" in item and item.get("section") == "tests" and not item.get("readonly") and item.get("risk") == "high"]
    proof = lambda item: item.get("evidence_of") or {}
    return {"mutations": [item["scenario"] for item in queued if proof(item).get("mutation") == "pending"],
            "judge": [item["scenario"] for item in queued if proof(item).get("mutation") == "none" and proof(item).get("judge") is None]}


def listed(ids, limit=8):
    return ", ".join(ids[:limit]) + (f" и ещё {len(ids) - limit}" if len(ids) > limit else "")


def unproven_problems(inputs):
    found = unproven_tests(inputs)
    return ([f"мутации не прогонялись ({len(found['mutations'])}): {listed(found['mutations'])} — "
             "`sayso mutations-plan`, `sayso mutations`, пересборка с `--mutations`"] if found["mutations"] else []) + \
           ([f"нет ни мутации, ни судьи ({len(found['judge'])}): {listed(found['judge'])} — "
             "опиши мутацию в журнале или позови `sayso:judge` и пересобери с `--judge`"] if found["judge"] else [])


def answer_problems(inputs, number):
    """Ошибки ответа на раунд без проверки черновика: их же Stop-хук показывает агенту перед концом хода.
    Раунд implement отдаёт тесты на подпись, поэтому отвечает и за их доказательства."""
    folder = rounds_dir(inputs)
    request = json.loads((folder / f"{number}-request.json").read_text())
    response = json.loads((folder / f"{number}-response.json").read_text())
    problems = check_response(request, response, pack_items(inputs), pack_scope(inputs))
    return problems + (unapplied_problems(inputs) + unproven_problems(inputs) if request.get("kind") == IMPLEMENT else [])


def unapplied_problems(inputs):
    """Раунд implement начинается с переноса подписей: без него работа идёт по прежним подписям."""
    # approvals и rebuild сами импортируют rounds: импорт на уровне модуля замкнул бы цикл
    from sayso import approvals, rebuild
    try:
        saved = rebuild.load(inputs)
    except FileNotFoundError:
        return []
    if not saved.get("spec"):
        return []
    found = approvals.unapplied(inputs, saved["spec"], saved.get("journal"))
    return [f"подписи владельца не перенесены ({len(found)}): {listed(found)} — `sayso approve --pack {inputs} --draft {saved['spec']} --by <владелец>`"] if found else []


def draft_problems(inputs):
    """Ошибки черновика спеки и журнала исполнителя из pack.yaml пакета; у пакета, собранного до pack.yaml, спеки не узнать — пусто."""
    # rebuild и validate сами импортируют rounds: импорт на уровне модуля замкнул бы цикл
    from sayso import rebuild, validate
    try:
        saved = rebuild.load(inputs)
    except FileNotFoundError:
        return []
    if not saved.get("spec"):
        return []
    return ([f"черновик: {error}" for error in validate.check_draft(saved["spec"], inputs).errors]
            + [f"журнал: {error['where']}: {error['message']}" for error in validate.pack_journal_errors(saved)])


def main(argv=None, prog=None):
    parser = argparse.ArgumentParser(prog=prog, description="Пачки замечаний review-pack: ожидание и проверка ответа")
    commands = parser.add_subparsers(dest="command", required=True)
    pending = commands.add_parser("pending", help="захватить открытый раунд и напечатать его; код 1, если его нет")
    pending.add_argument("--inputs", required=True)
    pending.add_argument("--wait", type=int, default=0, help=f"ждать появления раунда, секунд; 0 — не ждать, в сессии — {WAIT_HINT}")
    pending.add_argument("--by", default="", help="кто берёт пачку: ветка или имя сессии")
    release = commands.add_parser("release", help="снять захват пачки, если взявшая её сессия больше не работает")
    release.add_argument("--inputs", required=True)
    release.add_argument("--round", type=int, required=True)
    check = commands.add_parser("check", help="проверить ответ на пачку")
    check.add_argument("--inputs", required=True)
    check.add_argument("--round", type=int, required=True)
    args = parser.parse_args(argv)

    if args.command == "release":
        release_round(args.inputs, args.round)
        print(f"Пачка {args.round} свободна")
        return 0

    if args.command == "pending":
        return wait_round(args.inputs, args.by or f"pid {os.getppid()}", args.wait)

    folder = rounds_dir(args.inputs)
    request_path, response_path = folder / f"{args.round}-request.json", folder / f"{args.round}-response.json"
    if not response_path.exists():
        print(f"Нет ответа: {response_path}")
        return 1
    response = json.loads(response_path.read_text())
    problems = answer_problems(args.inputs, args.round) + draft_problems(args.inputs)
    for warning in response_warnings(response):
        print(f"предупреждение: {warning}")
    print("\n".join(problems) if problems else f"Ответ на пачку {args.round} в порядке")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
