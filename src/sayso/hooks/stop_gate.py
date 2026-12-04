import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

from sayso.hooks.common import session_id

TIMEOUT = 8
BUDGET = 24
MAX_IDS = 8
MAX_DRAFT_ERRORS = 3


class HookError(Exception):
    pass


class OutOfTime(Exception):
    pass


DEADLINE = time.monotonic() + BUDGET


def run(command, cwd):
    left = DEADLINE - time.monotonic()
    if left <= 0:
        raise OutOfTime
    try:
        result = subprocess.run(command, cwd=cwd, capture_output=True, text=True, timeout=min(TIMEOUT, left))
    except subprocess.TimeoutExpired as error:
        if left < TIMEOUT:
            raise OutOfTime from error
        raise HookError(f"{' '.join(command[:3])}: {error}") from error
    except OSError as error:
        raise HookError(f"{' '.join(command[:3])}: {error}") from error
    return result


def read_json(path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}


def find_packs(cwd):
    home = Path(os.environ.get("REVIEW_PACK_HOME", Path.home() / ".review-pack"))
    registered = [Path(pack.get("inputs", "")) for pack in read_json(home / "packs.json").values() if isinstance(pack, dict)]
    local = [path.parent for name in ("review-pack", "sayso") for path in sorted((cwd / "local" / name).glob("*/pack.json"))]
    candidates = dict.fromkeys(path.resolve() for path in registered + local if path.is_relative_to(cwd))
    return [path for path in candidates if (path / "pack.json").exists() and (path / "pack.yaml").exists()]


def task_status(pack, cwd):
    """Старые пакеты без pack.yaml, пакеты других worktree и заархивированные спеки агент этого хода не исправит:
    `status` на них падает или называет чужой repo — пакет пропускается молча."""
    result = run(["sayso", "status", "--pack", str(pack), "--json"], cwd)
    if result.returncode != 0:
        return None
    facts = json.loads(result.stdout)
    if Path(facts["pack"]["repo"]).resolve() != cwd or not Path(facts["spec"]).is_dir():
        return None
    return facts


def draft_errors(facts, cwd):
    """draft-check.json пакета мог устареть, если агент исправил спеку и не пересобрал: проверяется сама спека.
    Сбой валидатора не мешает остальным проверкам пакета."""
    try:
        result = run(["sayso", "validate", "draft", "--spec", facts["spec"], "--json"], cwd)
        return json.loads(result.stdout).get("errors") or []
    except (HookError, ValueError, AttributeError):
        return []


def unproven(pack, state):
    """Задача без раундов подписывается в чате: ответа на раунд `implement`, который проверил бы доказательства, не будет."""
    tests = state.get("unproven") or {}
    ids = [*(tests.get("mutations") or []), *(tests.get("judge") or [])]
    if state.get("rounds") or not ids:
        return []
    more = f" и ещё {len(ids) - MAX_IDS}" if len(ids) > MAX_IDS else ""
    return [f"{pack}: тесты high без доказательства ({len(ids)}): {', '.join(ids[:MAX_IDS])}{more} — прогони мутации (`sayso mutations-plan`, "
            f"`sayso mutations`) или судью и пересобери пакет с `--mutations` и `--judge`: без этого владелец не подпишет тесты в чате"]


def unanswered(pack, state):
    """Раунд без ответа и без захвата, а его никто не ждёт: ни сессия в `rounds pending`, ни ответчик — владелец ждёт зря."""
    waiting = state.get("unclaimed_rounds") or []
    if not waiting or state.get("listening") or state.get("responder"):
        return []
    return [f"{pack}: пачка {waiting[0]} ждёт ответа: разбери её или запусти ожидание в фоне "
            f"`sayso rounds pending --inputs {pack} --by <ветка> --wait 86400`"]


def deaf(pack, facts, session):
    """Пакет этой сессии уже ходил через страницу, у владельца остался долг, а подписи со страницы никто не ждёт."""
    state = facts["pack"]
    if not session or session not in (state.get("session"), state.get("codex_session")) or not state.get("rounds") or state.get("open_rounds"):
        return []
    if state.get("listening") or state.get("responder") or not facts["gate"]["total"]:
        return []
    return [f"{pack}: страницу никто не слушает — подписи владельца до тебя не дойдут: запусти ожидание в фоне "
            f"`sayso rounds pending --inputs {pack} --by <ветка> --wait 86400`"]


def check(pack, facts, errors=(), session=""):
    found = []
    if errors:
        first = "; ".join(f"{error.get('where')}: {error.get('message')}" for error in errors[:MAX_DRAFT_ERRORS])
        found.append(f"{pack}: черновик спеки с ошибками ({len(errors)}): {first}; исправь и пересобери `sayso rebuild {pack}`")
    state = facts["pack"]
    if state["behind"]:
        found.append(f"{pack}: собран не на голове worktree ({state['head'][:9]}, а HEAD {state['worktree_head'][:9]}), "
                     f"пересобери: `sayso rebuild {pack}`")
    if state.get("changed_inputs"):
        found.append(f"{pack}: входы сборки пакета изменились ({', '.join(state['changed_inputs'])}), пересобери: `sayso rebuild {pack}`")
    ids = state["stale_items"]
    if ids:
        more = f" и ещё {len(ids) - MAX_IDS}" if len(ids) > MAX_IDS else ""
        found.append(f"{pack}: пункты устарели: {', '.join(ids[:MAX_IDS])}{more}, перепроверь их и пересобери: `sayso rebuild {pack}`")
    answer = state.get("last_answer") or {}
    if answer.get("problems"):
        found.append(f"{pack}: ответ на раунд {answer['round']} не проходит `sayso rounds check`: {'; '.join(answer['problems'][:MAX_DRAFT_ERRORS])}")
    found += unproven(pack, state) + unanswered(pack, state) + deaf(pack, facts, session)
    debt = f"{pack}: долг: {facts['gate']['total']} ({facts['gate']['verdict']}) — ждёт владельца, хук его не блокирует"
    return found + [debt] if found else []


def main():
    try:
        event = json.load(sys.stdin)
    except json.JSONDecodeError:
        return 0
    if not isinstance(event, dict) or event.get("stop_hook_active"):
        return 0
    cwd = Path(event.get("cwd") or os.getcwd()).resolve()
    packs = find_packs(cwd)
    if not packs or not shutil.which("sayso"):
        return 0
    found = []
    try:
        for done, pack in enumerate(packs):
            facts = task_status(pack, cwd)
            found += check(pack, facts, draft_errors(facts, cwd), session_id(event)) if facts else []
    except OutOfTime:
        print(f"sayso stop-хук: не успел проверить {len(packs) - done} пакетов", file=sys.stderr)
    except (HookError, OSError, ValueError, KeyError) as error:
        print(f"sayso stop-хук пропущен: {error}", file=sys.stderr)
        return 0
    if found:
        print(json.dumps({"decision": "block", "reason": "\n".join(found)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
