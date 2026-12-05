import argparse
import contextlib
from datetime import datetime
from pathlib import Path
import subprocess
import sys

import yaml

from sayso import page, pins, rounds, task_pack, validate

OPTIONAL = (("repo_extra", "--repo-extra"), ("mutations", "--mutations"), ("weakening", "--weakening"), ("judge", "--judge"),
            ("verify", "--verify"), ("rework_done", "--rework-done"), ("config", "--config"),
            ("slots", "--slots"), ("experiment", "--experiment"), ("journal", "--journal"))
DRAFT_CHECK = "draft-check.json"
REBUILD_FAILURE = "rebuild-failure.json"


def load(pack):
    path = Path(pack) / task_pack.PACK_ARGS
    if not path.exists():
        raise FileNotFoundError(f"Нет {path}: пакет собран до pack.yaml, пересобери его sayso task-pack")
    saved = yaml.safe_load(path.read_text())
    if not isinstance(saved, dict):
        raise ValueError(f"{path}: ожидается словарь настроек пакета")
    return saved


def task_args(saved, head):
    args = ["--spec", saved["spec"], "--repo", saved["repo"], "--out", saved["out"],
            "--head", head, "--title", saved["title"], "--subtitle", saved.get("subtitle") or ""]
    for key, flag in OPTIONAL:
        if saved.get(key):
            args += [flag, saved[key]]
    return args


def page_args(saved, pack, head):
    return ["--inputs", str(pack), "--head", head, "--title", saved["title"], "--subtitle", saved.get("subtitle") or "",
            "--out", str(Path(pack) / "page.html"), *(["--config", saved["config"]] if saved.get("config") else [])]


def draft_check(pack, saved, head):
    """Черновая проверка спеки и журнала исполнителя в draft-check.json пакета: ошибки не валят пересборку, но страница их показывает."""
    spec = saved["spec"]
    try:
        found = validate.check_draft(spec, pack).found
    except Exception as error:
        found = {"errors": [{"where": str(spec), "message": f"черновая проверка упала: {error}"}], "warnings": []}
    errors = found["errors"] + validate.pack_journal_errors(saved)
    result = {"head": head, "errors": errors, "warnings": len(found["warnings"]), "warning_details": found["warnings"],
              "at": datetime.now().isoformat(timespec="seconds")}
    rounds.write_json(Path(pack) / DRAFT_CHECK, result)
    return result


def main(argv=None, prog=None):
    parser = argparse.ArgumentParser(prog=prog, description="Пересборка пакета задачи по аргументам из pack.yaml: task-pack и страница")
    parser.add_argument("pack", help="каталог пакета с pack.yaml")
    parser.add_argument("--head", help="коммит worktree; по умолчанию текущий HEAD репозитория из pack.yaml")
    parser.add_argument("--keep-pins", action="store_true", help="сохранить файл подписей тестов без изменений")
    args = parser.parse_args(argv)
    pack = Path(args.pack).resolve()
    try:
        saved = {**load(pack), "out": str(pack)}
        if not all(isinstance(saved.get(key), str) and saved[key] for key in ("repo", "spec")) or not isinstance(saved.get("title"), str):
            raise ValueError(f"{pack / task_pack.PACK_ARGS}: нужны пути repo и spec и строка title")
    except (OSError, ValueError, yaml.YAMLError) as error:
        print(error, file=sys.stderr)
        return 1
    head = args.head or subprocess.run(["git", "-C", saved["repo"], "rev-parse", "--short", "HEAD"],
                                       capture_output=True, text=True, check=True).stdout.strip()
    code = task_pack.main(task_args(saved, head), prog="sayso task-pack")
    if code:
        return code
    if not args.keep_pins:
        pins_path = Path(saved["spec"]) / pins.PINS_FILE
        before = pins_path.read_bytes() if pins_path.exists() else None
        marked = pins.mark_stale_file(pack, saved["spec"])
        if before is not None and before != pins_path.read_bytes():
            if marked > 0:
                print(f"Подписи тестов устарели, тело изменилось: помечено stale в {pins.PINS_FILE} — {marked}")
            code = task_pack.main(task_args(saved, head), prog="sayso task-pack")
            if code:
                return code
    checked = draft_check(pack, saved, head)
    print(f"Черновик: ошибок {len(checked['errors'])}, предупреждений {checked['warnings']}")
    # page берёт репозиторий из текущего каталога
    with contextlib.chdir(saved["repo"]):
        code = page.main(page_args(saved, pack, head), prog="sayso page")
    if code == 0:
        (pack / REBUILD_FAILURE).unlink(missing_ok=True)
    return code


if __name__ == "__main__":
    sys.exit(main())
