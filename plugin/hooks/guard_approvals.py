import json
from pathlib import Path, PurePath
import sys

PROTECTED = {"approvals.yaml": "только `sayso approve` по оценкам владельца в консоли",
             "pins.yaml": "только `sayso pin-approve` по оценкам владельца в консоли",
             "waivers.yaml": "только владелец: waiver — его решение принять долг"}
REASON = ("{name} — решения владельца, агенту запись в него запрещена. "
          "Файл пишет {writer}; если подпись или waiver нужны, попроси владельца разобрать пункт.")
AMENDMENT_REASON = "поправка рамок без решения владельца: пусть владелец снимет пункт на странице (Рамки)"
AMENDMENT_MARK = "removes_non_goals"
ROUNDS = "local/review-pack/*/rounds/*-request.json"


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


def owner_amended(cwd):
    for path in Path(cwd).glob(ROUNDS):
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
    tool_input = event.get("tool_input") or {}
    path = tool_input.get("file_path") or ""
    name = PurePath(path).name
    if name in PROTECTED:
        deny(REASON.format(name=name, writer=PROTECTED[name]))
    elif name == "change.yaml" and adds_amendment(tool_input, path) and not owner_amended(event.get("cwd") or "."):
        deny(AMENDMENT_REASON)
    return 0


if __name__ == "__main__":
    sys.exit(main())
