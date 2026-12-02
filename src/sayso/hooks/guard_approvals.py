import json
import os
from pathlib import Path
import sys

from sayso.hooks.common import changes, paths

PROTECTED = {"approvals.yaml": "только `sayso approve` по оценкам владельца в консоли",
             "pins.yaml": "только `sayso pin-approve` по оценкам владельца в консоли",
             "waivers.yaml": "только владелец: waiver — его решение принять долг",
             "verdicts.json": "страница `sayso serve` или хук по ответу владельца в AskUserQuestion (`sayso chat questions`)"}
REASON = ("{name} — решения владельца, агенту запись в него запрещена. "
          "Файл пишет {writer}; если подпись или waiver нужны, попроси владельца разобрать пункт.")
AMENDMENT_REASON = "поправка рамок без решения владельца: пусть владелец снимет пункт на странице (Рамки)"
AMENDMENT_MARK = "removes_non_goals"


def deny(reason):
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                             "permissionDecisionReason": reason}}, ensure_ascii=False))


def adds_amendment(tool_input, path):
    """Новых `removes_non_goals` в результате правки больше, чем было в заменяемом тексте."""
    edits = tool_input.get("edits") or [tool_input]
    new = sum(str(edit.get("new_string") or "").count(AMENDMENT_MARK) for edit in edits)
    old = sum(str(edit.get("old_string") or "").count(AMENDMENT_MARK) for edit in edits)
    if "content" in tool_input:
        new = str(tool_input["content"]).count(AMENDMENT_MARK)
        old = Path(path).read_text().count(AMENDMENT_MARK) if Path(path).is_file() else 0
    return new > old


def pack_dirs(cwd):
    """Пакет задачи лежит где угодно внутри worktree: кроме local/review-pack берутся зарегистрированные у сервера, как в stop_gate."""
    home = Path(os.environ.get("REVIEW_PACK_HOME", Path.home() / ".review-pack"))
    try:
        packs = json.loads((home / "packs.json").read_text()).values()
    except (OSError, ValueError, AttributeError):
        packs = []
    registered = [Path(pack.get("inputs", "")) for pack in packs if isinstance(pack, dict)]
    return [*[path for path in registered if path.is_relative_to(cwd)], *(cwd / "local" / "review-pack").glob("*")]


def owner_amended(cwd):
    cwd = Path(cwd).resolve()
    for path in (request for pack in pack_dirs(cwd) for request in pack.glob("rounds/*-request.json")):
        try:
            if json.loads(path.read_text()).get("kind") == "amendment":
                return True
        except (OSError, ValueError):
            continue
    return False


def main():
    try:
        event = json.load(sys.stdin)
    except json.JSONDecodeError:
        return 0
    if not isinstance(event, dict):
        return 0
    cwd = event.get("cwd") or "."
    try:
        edits = changes(event)
    except ValueError as error:
        deny(str(error))
        return 0
    for edit in edits:
        for path in paths(edit, cwd):
            name = path.name
            if name in PROTECTED:
                deny(REASON.format(name=name, writer=PROTECTED[name]))
                return 0
            if name == "change.yaml" and adds_amendment(edit, path) and not owner_amended(cwd):
                deny(AMENDMENT_REASON)
                return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
