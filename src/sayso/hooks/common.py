import json
from pathlib import Path
import sys


def patch_changes(patch):
    if not isinstance(patch, str):
        raise ValueError("apply_patch не содержит текст патча")
    lines = patch.strip().splitlines()
    if not lines or lines[0] != "*** Begin Patch" or lines[-1] != "*** End Patch":
        raise ValueError("Не удалось разобрать границы apply_patch")
    changes = []
    current = None
    for line in lines[1:-1]:
        if line.startswith(("*** Add File: ", "*** Update File: ", "*** Delete File: ")):
            operation, path = line[4:].split(": ", 1)
            if not path.strip():
                raise ValueError("Пустой путь apply_patch")
            current = {"file_path": path, "old_string": "", "new_string": "", "deleted": operation == "Delete File"}
            changes.append(current)
        elif current is None:
            raise ValueError("Не удалось определить файл apply_patch")
        elif line.startswith("*** Move to: "):
            path = line[len("*** Move to: "):]
            if not path.strip() or current.get("source_path") or current["deleted"]:
                raise ValueError("Некорректное переименование apply_patch")
            current["source_path"], current["file_path"] = current["file_path"], path
        elif current["deleted"]:
            raise ValueError("Содержимое после удаления файла apply_patch")
        elif line == "@@" or line.startswith("@@ ") or line == "*** End of File":
            continue
        elif line.startswith("+"):
            current["new_string"] += line[1:] + "\n"
        elif line.startswith("-"):
            current["old_string"] += line[1:] + "\n"
        elif line.startswith(" ") or line == "":
            current["old_string"] += line[1:] + "\n"
            current["new_string"] += line[1:] + "\n"
        else:
            raise ValueError("Неизвестная строка apply_patch")
    return changes


def changes(event):
    data = event.get("tool_input") or {}
    if str(event.get("tool_name", "")).split(".")[-1] == "apply_patch":
        if not isinstance(data, (dict, str)):
            raise ValueError("Непонятный вход apply_patch")
        patch = data if isinstance(data, str) else data.get("command") or data.get("patch") or data.get("input") or ""
        return patch_changes(patch)
    return [data] if isinstance(data, dict) and data.get("file_path") else []


def paths(change, cwd):
    original = [Path(cwd) / path for path in (change.get("source_path"), change.get("file_path")) if path]
    return list(dict.fromkeys([*original, *(path.resolve() for path in original)]))


def post_errors(message, codex=False, warning="", dsh=False):
    if codex and message:
        print("\n".join(filter(None, (message, warning))), file=sys.stderr)
        return 2
    output = {}
    if message:
        output.update(decision="block", reason=message)
    if warning:
        if dsh:
            output["hookSpecificOutput"] = {"hookEventName": "PostToolUse", "additionalContext": warning}
        else:
            output["systemMessage"] = warning
    if output:
        print(json.dumps(output, ensure_ascii=False))
    return 0


def session_id(event):
    return event.get("session_id") or event.get("thread_id") or ""
