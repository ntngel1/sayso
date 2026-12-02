import json
from pathlib import Path
import shutil
import subprocess
import sys

from sayso.hooks.common import changes, paths, post_errors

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


def main(codex=False):
    try:
        event = json.load(sys.stdin)
    except json.JSONDecodeError:
        return 0
    if not isinstance(event, dict):
        return 0
    if not shutil.which("sayso"):
        return 0
    try:
        edited = [path for edit in changes(event) for path in paths(edit, event.get("cwd") or ".")]
    except ValueError:
        return 0
    specs = {draft_dir(path): path.name for path in edited if draft_dir(path)}
    found = [reason(name, errors) for spec, name in specs.items() if (errors := draft_errors(spec))]
    if found:
        return post_errors("\n".join(found), codex)
    return 0


if __name__ == "__main__":
    sys.exit(main())
