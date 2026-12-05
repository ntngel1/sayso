import contextlib
import io
import json
import subprocess
import sys
from urllib.parse import unquote, urlsplit

from sayso import approvals, chat, rounds
from sayso.hooks import check_draft, guard_approvals, shell_guard, stop_gate
from sayso.hooks.common import post_errors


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
    if any(not isinstance(q, dict) or not isinstance(q.get("id"), str) or not isinstance(q.get("question"), str)
           or q["id"] != chat.asked_id(q["question"]) or not isinstance(q.get("options"), list)
           or not all(isinstance(option, dict) for option in q["options"]) for q in questions):
        raise ValueError("Неверный идентификатор или формат вопроса Codex")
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


def reply_ids(prompt):
    if not isinstance(prompt, str):
        return []
    prompt = prompt.strip()
    tag = "send_user_message_question_reply"
    if prompt.startswith(f"<{tag}>") and prompt.endswith(f"</{tag}>"):
        prompt = prompt[len(tag) + 2:-(len(tag) + 3)].strip()
    if not prompt.startswith("["):
        return []
    try:
        replies = json.loads(prompt)
    except ValueError:
        return []
    if not isinstance(replies, list):
        return []
    return [chat.asked_id(reply["question"]) for reply in replies
            if isinstance(reply, dict) and isinstance(reply.get("question"), str) and "questionItemId" in reply and "answer" in reply]


def card_packs(event, ids):
    ids = {item_id for item_id in ids if item_id}
    if not ids:
        return {}
    result = {}
    for pack in chat.find_packs(event["cwd"], worktrees=True):
        cards = approvals.packed_items(pack)
        matches = ids.intersection(cards)
        if chat.TESTS_ID in ids and any("pin" in item for item in cards.values()):
            matches.add(chat.TESTS_ID)
        if matches:
            result[pack] = matches
    return result


def chat_answer(event):
    name = event.get("hook_event_name")
    if name == "UserPromptSubmit":
        return "\n".join(chat.page_receipt(pack, item_id) for pack, ids in card_packs(event, reply_ids(event.get("prompt"))).items()
                         for item_id in sorted(ids))
    if name != "PostToolUse":
        return ""
    tool = str(event.get("tool_name") or "").removeprefix("functions.")
    questions = (event.get("tool_input") or {}).get("questions") or []
    if tool == "request_user_input_async":
        ids = [chat.asked_id(q.get("title")) for q in questions if isinstance(q, dict)]
        return "\n".join(f"{item_id}: ответ на отложенный вопрос останется в чате; для подписи открой карточку. {chat.card_link(pack, item_id)}"
                         for pack, found in card_packs(event, ids).items() for item_id in sorted(found))
    if tool != "request_user_input":
        return ""
    by_pack = card_packs(event, (chat.asked_id(q.get("question")) for q in questions if isinstance(q, dict)))
    if not by_pack:
        return ""
    def fallback(pack, ids):
        return [chat.page_receipt(pack, item_id) for item_id in sorted(ids)]
    try:
        converted = question_event(event)
    except (ValueError, KeyError, TypeError, AttributeError):
        return "\n".join(text for pack, ids in by_pack.items() for text in fallback(pack, ids))
    texts = []
    routed = set()
    for pack, ids in by_pack.items():
        found = chat.plan(pack)
        expected = {q["id"]: q for q in chat.client_questions(found["questions"], "codex")}
        matches = [q for q in questions if q["id"] in expected and chat.same(q, expected[q["id"]])]
        if matches:
            routed.update(q["id"] for q in matches)
            result = chat.answer(pack, {**converted, "tool_input": {"questions": matches}}, client="codex")
            texts.append(chat.answer_text(result))
            texts.extend(chat.page_receipt(pack, item_id) for item_id in result["refused"])
        verdicts = rounds.read_complete_json(pack / "verdicts.json") or {}
        for q in questions:
            item_id = q["id"]
            item, verdict = found["items"].get(item_id), verdicts.get(item_id) or {}
            reply = converted["tool_response"]["answers"].get(q["question"])
            if item_id in routed or not item or not verdict.get("chat") or not reply or approvals.verdict_state(verdict, item) != "ok":
                continue
            original = chat.client_questions([chat.versioned(chat.question(item), pack, [item])], "codex")
            if original and chat.same(q, original[0]) and all(verdict.get(k) == v for k, v in chat.chosen(item, reply.strip()).items()):
                routed.add(item_id)
                texts.append(chat.receipt_state(pack, item_id)[0])
    for pack, ids in by_pack.items():
        texts.extend(fallback(pack, ids - routed))
    return "\n".join(text for text in texts if text)


def main(action):
    try:
        event = json.load(sys.stdin)
        if not isinstance(event, dict):
            raise ValueError("Событие должно быть объектом")
        if action == "chat":
            text = chat_answer(event)
            if text:
                name = "UserPromptSubmit" if event.get("hook_event_name") == "UserPromptSubmit" else "PostToolUse"
                print(json.dumps({"systemMessage": text, "hookSpecificOutput": {"hookEventName": name, "additionalContext": text}}, ensure_ascii=False))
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
