import contextlib
import io
import json
import sys

from sayso import chat
from sayso.hooks import check_draft, guard_approvals, stop_gate


def question_event(event):
    questions = (event.get("input") or {}).get("questions")
    result = event.get("result") or {}
    output = result.get("output") or {}
    metadata = result.get("metadata") or {}
    replies = output.get("answers", metadata.get("answers"))
    if not isinstance(questions, list) or not isinstance(replies, list) or len(questions) != len(replies):
        raise ValueError("Ответы question не соответствуют списку вопросов; оценки не записаны")
    if "answers" in output and "answers" in metadata and output["answers"] != metadata["answers"]:
        raise ValueError("Ответы question в output и metadata различаются; оценки не записаны")
    asked, answers = [], {}
    for question, selected in zip(questions, replies):
        if not isinstance(question, dict) or not isinstance(question.get("question"), str):
            raise ValueError("Непонятный вопрос question; оценки не записаны")
        if not isinstance(selected, list) or any(not isinstance(reply, str) for reply in selected):
            raise ValueError("Непонятный ответ question; оценки не записаны")
        asked.append({**question, "multiSelect": question.get("multiple", False)})
        if len(selected) == 1:
            answers[question["question"]] = selected[0]
    if len({question["question"] for question in asked}) != len(asked):
        raise ValueError("Вопросы question повторяются; оценки не записаны")
    return {"cwd": event.get("cwd"), "session_id": event.get("sessionID"), "tool_name": "AskUserQuestion",
            "tool_input": {"questions": asked}, "tool_response": {"answers": answers}}


def normalize(event):
    tool = str(event.get("tool", "")).split(".")[-1]
    data = event.get("input")
    if tool == "question":
        return question_event(event)
    if tool in ("patch", "apply_patch"):
        tool = "apply_patch"
        if isinstance(data, dict):
            data = {"patch": data.get("patchText") or data.get("patch") or data.get("command") or data.get("input")}
    elif tool in ("write", "edit", "multiedit"):
        if not isinstance(data, dict) or not (data.get("path") or data.get("filePath") or data.get("file_path")):
            raise ValueError(f"Непонятный вход {tool}: нет пути файла")
        def edit(item):
            return {**item, "old_string": item.get("oldString", item.get("old_string", "")),
                    "new_string": item.get("newString", item.get("new_string", ""))}
        data = {**edit(data), "file_path": data.get("path") or data.get("filePath") or data.get("file_path")}
        if "edits" in data:
            data["edits"] = [edit(item) for item in data["edits"]]
    return {"cwd": event.get("cwd"), "session_id": event.get("sessionID"), "tool_name": tool, "tool_input": data}


def main(action):
    try:
        event = normalize(json.load(sys.stdin))
    except (ValueError, TypeError, AttributeError) as error:
        print(json.dumps({"reason": f"Не удалось разобрать событие OpenCode: {error}"}, ensure_ascii=False))
        return 1
    output = io.StringIO()
    with contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()), contextlib.ExitStack() as stack:
        original = sys.stdin
        sys.stdin = io.StringIO(json.dumps(event))
        stack.callback(setattr, sys, "stdin", original)
        if action == "chat":
            code = chat.main(["answer"]) if event["tool_name"] == "AskUserQuestion" else 0
        else:
            code = {"guard": guard_approvals.main, "draft": check_draft.main, "stop": stop_gate.main}[action]()
    if action == "chat":
        text = output.getvalue().strip()
        print(json.dumps({"context": text} if text else {}, ensure_ascii=False))
        return code
    result = json.loads(output.getvalue()) if output.getvalue().strip() else {}
    reason = result.get("reason") or result.get("hookSpecificOutput", {}).get("permissionDecisionReason")
    if action in ("draft", "stop") and result.get("systemMessage"):
        result = {"context": "\n".join(filter(None, (reason, result["systemMessage"])))}
    else:
        result = {"reason": reason} if reason else {}
    print(json.dumps(result, ensure_ascii=False))
    return 0
