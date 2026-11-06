import json
from pathlib import PurePath
import sys

PROTECTED = {"approvals.yaml": "только `mandate approve` по оценкам владельца в консоли",
             "pins.yaml": "только `mandate pin-approve` по оценкам владельца в консоли",
             "waivers.yaml": "только владелец: waiver — его решение принять долг"}
REASON = ("{name} — решения владельца, агенту запись в него запрещена. "
          "Файл пишет {writer}; если подпись или waiver нужны, попроси владельца разобрать пункт.")


def main():
    try:
        event = json.load(sys.stdin)
    except json.JSONDecodeError:
        return 0
    path = (event.get("tool_input") or {}).get("file_path") or ""
    name = PurePath(path).name
    if name in PROTECTED:
        reason = REASON.format(name=name, writer=PROTECTED[name])
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                 "permissionDecisionReason": reason}}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
