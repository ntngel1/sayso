import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from urllib.parse import unquote, urlsplit

from sayso import chat
from sayso.hooks import check_draft, guard_approvals, shell_guard, stop_gate
from sayso.hooks.common import post_errors, session_id


def response(value):
    if isinstance(value, list):
        if len(value) != 1 or value[0].get("type") != "input_text":
            raise ValueError("Непонятный структурированный результат Codex")
        value = value[0]["text"]
    if isinstance(value, str):
        return json.loads(value)
    return value


def question_event(event):
    questions = event.get("tool_input", {}).get("questions")
    result = response(event.get("tool_response"))
    if not isinstance(questions, list) or not isinstance(result, dict) or not isinstance(result.get("answers"), dict):
        raise ValueError("Нет структурированных ответов request_user_input")
    ids = [question["id"] for question in questions]
    if len(set(ids)) != len(ids) or len({question["question"] for question in questions}) != len(questions):
        raise ValueError("Вопросы или их идентификаторы повторяются")
    answers = {}
    for question in questions:
        if question.get("isSecret"):
            raise ValueError("Скрытый ответ не является подписью")
        selected = result["answers"].get(question["id"], {}).get("answers", [])
        if not isinstance(selected, list) or any(not isinstance(value, str) for value in selected):
            raise ValueError("Непонятный ответ request_user_input")
        if len(selected) == 1:
            answers[question["question"]] = selected[0]
    return {**event, "tool_name": "AskUserQuestion", "tool_response": {"answers": answers}}


def pending_path(event, call):
    home = Path(os.environ.get("REVIEW_PACK_HOME", Path.home() / ".review-pack"))
    key = hashlib.sha256(f"{Path(event['cwd']).resolve()}\0{session_id(event)}\0{call}".encode()).hexdigest()
    return home / "codex-questions" / f"{key}.json"


def remember(event):
    if response(event.get("tool_response")) != {"accepted": True}:
        return ""
    call = event.get("tool_use_id")
    if not call or not session_id(event):
        raise ValueError("Нет идентификатора вызова или сессии для отложенного вопроса")
    questions = event.get("tool_input", {}).get("questions")
    expected = {question["title"]: question for pack in chat.find_packs(event["cwd"])
                for question in chat.client_questions(chat.plan(pack)["questions"], "codex-async")}
    if not isinstance(questions, list) or not questions:
        return ""
    found = {str(index): question for index, question in enumerate(questions) if expected.get(question.get("title")) == question}
    if found:
        path = pending_path(event, call)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(found, ensure_ascii=False))
    return ""


def async_answers(event):
    try:
        replies = json.loads(event.get("prompt", ""))
    except ValueError:
        return ""
    if not isinstance(replies, list) or not session_id(event):
        return ""
    texts = []
    for reply in replies:
        if not isinstance(reply, dict) or not isinstance(reply.get("questionItemId"), str):
            continue
        try:
            tool, call, index = json.loads(reply["questionItemId"])
            if tool != "request_user_input_async" or not isinstance(call, str) or not isinstance(index, int):
                continue
            path = pending_path(event, call)
            saved = json.loads(path.read_text())
        except (OSError, ValueError, TypeError):
            continue
        question = saved.get(str(index))
        if not question or reply.get("question") != question["title"] or not isinstance(reply.get("answer"), str):
            continue
        matched = False
        for pack in chat.find_packs(event["cwd"]):
            found = chat.plan(pack)
            for current in found["questions"]:
                if chat.client_questions([current], "codex-async")[0] == question:
                    matched = True
                    converted = {**event, "tool_input": {"questions": [current]},
                                 "tool_response": {"answers": {current["question"]: reply["answer"]}}}
                    texts.append(chat.answer_text(chat.answer(pack, converted)))
        if not matched:
            texts.append("Ответ Codex не записан: вопрос устарел, пункт уже оценён или пакет больше не допускает подпись в чате")
        saved.pop(str(index))
        if saved:
            path.write_text(json.dumps(saved, ensure_ascii=False))
        else:
            path.unlink()
    return "\n".join(text for text in texts if text)


def chat_answer(event):
    if event.get("hook_event_name") == "UserPromptSubmit":
        return async_answers(event)
    if event.get("tool_name") == "request_user_input_async":
        return remember(event)
    if event.get("tool_name") != "request_user_input":
        return ""
    converted = question_event(event)
    return "\n".join(text for pack in chat.find_packs(event["cwd"])
                     if (text := chat.answer_text(chat.answer(pack, converted))))


def main(action):
    try:
        event = json.load(sys.stdin)
        if not isinstance(event, dict):
            raise ValueError("Событие должно быть объектом")
        if action == "chat":
            text = chat_answer(event)
            if text:
                name = "UserPromptSubmit" if event.get("hook_event_name") == "UserPromptSubmit" else "PostToolUse"
                print(json.dumps({"hookSpecificOutput": {"hookEventName": name, "additionalContext": text}}, ensure_ascii=False))
            return 0
        if event.get("tool_cwd"):
            cwd = event["tool_cwd"]
            if cwd.startswith("file://"):
                cwd = unquote(urlsplit(cwd).path)
            event = {**event, "cwd": cwd}
        if event.get("tool_name") == "Bash" and action == "guard":
            reason = shell_guard.reason(event)
            if reason:
                guard_approvals.deny(reason)
            return 0
        if event.get("tool_name") == "Bash" and action == "draft":
            return shell_guard.check_drafts(event)
        with contextlib.ExitStack() as stack:
            original = sys.stdin
            sys.stdin = io.StringIO(json.dumps(event))
            stack.callback(setattr, sys, "stdin", original)
            if action == "draft":
                return check_draft.main(codex=True)
            return {"guard": guard_approvals.main, "stop": stop_gate.main}[action]()
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, subprocess.TimeoutExpired) as error:
        text = f"Хук Codex sayso не выполнен: {error}"
        if action == "guard":
            guard_approvals.deny(text)
            return 0
        if action == "draft":
            return post_errors("", codex=True, warning=text)
        print(text, file=sys.stderr)
        return 2
