import json
from pathlib import Path
import shutil
import subprocess
import sys

TIMEOUT = 15
MAX_LINES = 12
MARKER = "change.yaml"


def draft_dir(file_path):
    """Каталог черновика узнаётся по change.yaml: у spec/<capability>/ тоже есть scenarios.yaml, но не change.yaml."""
    for folder in Path(file_path).resolve().parents:
        if (folder / MARKER).is_file():
            return folder
    return None


def draft_errors(spec):
    try:
        result = subprocess.run(["sayso", "validate", "draft", "--spec", str(spec), "--json"],
                                capture_output=True, text=True, timeout=TIMEOUT)
        return json.loads(result.stdout).get("errors") or []
    except (OSError, subprocess.TimeoutExpired, ValueError, AttributeError):
        return []


def reason(name, errors):
    lines = [f"{error.get('where')}: {error.get('message')}" for error in errors[:MAX_LINES]]
    more = [f"и ещё {len(errors) - MAX_LINES}"] if len(errors) > MAX_LINES else []
    return "\n".join([f"Черновик спеки с ошибками после правки {name}, исправь до следующего шага:", *lines, *more])


def main():
    try:
        event = json.load(sys.stdin)
    except json.JSONDecodeError:
        return 0
    if not isinstance(event, dict):
        return 0
    file_path = (event.get("tool_input") or {}).get("file_path")
    spec = draft_dir(Path(event.get("cwd") or ".") / file_path) if file_path else None
    if not spec or not shutil.which("sayso"):
        return 0
    errors = draft_errors(spec)
    if errors:
        print(json.dumps({"decision": "block", "reason": reason(Path(file_path).name, errors)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
