import json
from pathlib import PurePath
import sys

PROTECTED = "approvals.yaml"
REASON = ("approvals.yaml — подписи владельца, агенту запись в него запрещена. "
          "Файл пишет только `mandate approve` по оценкам владельца в консоли; "
          "если подпись нужна, попроси владельца разобрать пункт в консоли.")


def main():
    try:
        event = json.load(sys.stdin)
    except json.JSONDecodeError:
        return 0
    path = (event.get("tool_input") or {}).get("file_path") or ""
    if PurePath(path).name == PROTECTED:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                 "permissionDecisionReason": REASON}}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
