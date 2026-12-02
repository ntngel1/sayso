import json
import shutil
import subprocess
import sys

TIMEOUT = 20


def command():
    """Хук DSH запускает sayso по абсолютному пути, а PATH процесса может быть без ~/.local/bin."""
    return ["sayso"] if shutil.which("sayso") else [sys.executable, "-m", "sayso.cli"]


def answers(event):
    """Ответы ask_user_question по id: пропуск вопроса и выбор нескольких вариантов ответом не считаются."""
    response = event.get("tool_response")
    if isinstance(response, str):
        try:
            response = json.loads(response)
        except ValueError:
            return {}
    replies = {reply.get("id"): reply for reply in (response.get("answers") if isinstance(response, dict) else None) or []
               if isinstance(reply, dict)}
    found = {}
    for asked in (event.get("tool_input") or {}).get("questions") or []:
        if not isinstance(asked, dict):
            continue
        reply = replies.get(asked.get("id")) or {}
        selected = reply.get("selected") or []
        chosen = reply.get("custom") or (selected[0] if len(selected) == 1 else "")
        if chosen and asked.get("question"):
            found[asked["question"]] = chosen
    return found


def claude_event(event):
    """DSH отдаёт вопросы и ответ в snake_case, ответ — строкой JSON; sayso ждёт форму AskUserQuestion."""
    questions = [{key: value for key, value in (("question", asked.get("question")), ("header", asked.get("header")),
                                                ("options", asked.get("options")), ("multiSelect", asked.get("multi_select")))
                  if value is not None}
                 for asked in (event.get("tool_input") or {}).get("questions") or [] if isinstance(asked, dict)]
    return {**event, "tool_name": "AskUserQuestion", "tool_input": {"questions": questions},
            "tool_response": {"answers": answers(event)}}


def main(dsh=False):
    raw = sys.stdin.read()
    if dsh:
        try:
            raw = json.dumps(claude_event(json.loads(raw)), ensure_ascii=False)
        except (TypeError, ValueError):
            return 0
    try:
        result = subprocess.run([*command(), "chat", "answer"], input=raw, capture_output=True, text=True, timeout=TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        return 0
    text = result.stdout.strip()
    if result.returncode == 0 and text:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": text}}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
