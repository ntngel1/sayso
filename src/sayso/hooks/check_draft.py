import json
from pathlib import Path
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
    command = ["sayso", "validate", "draft", "--spec", str(spec), "--json"]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RuntimeError(str(error)) from error
    return validator_errors(result)


def validator_errors(result):
    if result.returncode not in (0, 1):
        detail = result.stderr.strip().splitlines()
        raise RuntimeError(detail[-1] if detail else f"`sayso validate draft` завершился с кодом {result.returncode}")
    try:
        errors = json.loads(result.stdout)["errors"]
    except (ValueError, KeyError, TypeError) as error:
        detail = result.stderr.strip().splitlines()
        raise RuntimeError(detail[-1] if detail else "`sayso validate draft` не вернул отчёт JSON с полем errors") from error
    if (not isinstance(errors, list) or any(not isinstance(error, dict) for error in errors)
            or bool(errors) != (result.returncode == 1)):
        raise RuntimeError("`sayso validate draft` вернул некорректный отчёт JSON")
    return errors


def reason(name, errors):
    lines = [f"{error.get('where')}: {error.get('message')}" for error in errors[:MAX_LINES]]
    more = [f"и ещё {len(errors) - MAX_LINES}"] if len(errors) > MAX_LINES else []
    return "\n".join([f"Черновик спеки с ошибками после правки {name}, исправь до следующего шага:", *lines, *more])


def check_specs(specs, codex=False, dsh=False):
    found, warnings = [], []
    for spec, name in specs.items():
        try:
            if errors := draft_errors(spec):
                found.append(reason(name, errors))
        except RuntimeError as error:
            warnings.append(f"Не удалось проверить черновик {spec}: {error}")
    return post_errors("\n".join(found), codex=codex, warning="\n".join(warnings), dsh=dsh)


def main(codex=False, dsh=False):
    try:
        event = json.load(sys.stdin)
    except json.JSONDecodeError:
        return 0
    if not isinstance(event, dict):
        return 0
    try:
        edited = [path for edit in changes(event) for path in paths(edit, event.get("cwd") or ".")]
    except ValueError:
        return 0
    specs = {folder: path.name for path in edited if (folder := draft_dir(path))}
    return check_specs(specs, codex=codex, dsh=dsh)


if __name__ == "__main__":
    sys.exit(main())
