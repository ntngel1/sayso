import json
from pathlib import PurePath
import sys

PROTECTED = {"approvals.yaml": "mandate approve", "pins.yaml": "mandate pin-approve"}
REASON = ("{name} — подписи владельца, агенту запись в него запрещена. "
          "Файл пишет только `{command}` по оценкам владельца в консоли; "
          "если подпись нужна, попроси владельца разобрать пункт в консоли.")


def main():
    try:
        event = json.load(sys.stdin)
    except json.JSONDecodeError:
        return 0
    path = (event.get("tool_input") or {}).get("file_path") or ""
    name = PurePath(path).name
    if name in PROTECTED:
        reason = REASON.format(name=name, command=PROTECTED[name])
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                 "permissionDecisionReason": reason}}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
