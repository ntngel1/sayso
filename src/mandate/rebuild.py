import argparse
import contextlib
from pathlib import Path
import subprocess
import sys

import yaml

from mandate import page, pins, task_pack

OPTIONAL = (("repo_extra", "--repo-extra"), ("mutations", "--mutations"), ("weakening", "--weakening"), ("judge", "--judge"),
            ("verify", "--verify"), ("rework_done", "--rework-done"), ("config", "--config"))


def load(pack):
    path = Path(pack) / task_pack.PACK_ARGS
    if not path.exists():
        raise FileNotFoundError(f"Нет {path}: пакет собран до pack.yaml, пересобери его mandate task-pack")
    return yaml.safe_load(path.read_text()) or {}


def task_args(saved, head):
    args = ["--spec", saved["spec"], "--journal", saved["journal"], "--repo", saved["repo"], "--out", saved["out"],
            "--head", head, "--title", saved["title"], "--subtitle", saved.get("subtitle") or ""]
    for key, flag in OPTIONAL:
        if saved.get(key):
            args += [flag, saved[key]]
    return args


def page_args(saved, pack, head):
    return ["--inputs", str(pack), "--head", head, "--title", saved["title"], "--subtitle", saved.get("subtitle") or "",
            "--out", str(Path(pack) / "page.html"), *(["--config", saved["config"]] if saved.get("config") else [])]


def main(argv=None, prog=None):
    parser = argparse.ArgumentParser(prog=prog, description="Пересборка пакета задачи по аргументам из pack.yaml: task-pack и страница")
    parser.add_argument("pack", help="каталог пакета с pack.yaml")
    parser.add_argument("--head", help="коммит worktree; по умолчанию текущий HEAD репозитория из pack.yaml")
    args = parser.parse_args(argv)
    pack = Path(args.pack).resolve()
    try:
        saved = {**load(pack), "out": str(pack)}
    except FileNotFoundError as error:
        print(error, file=sys.stderr)
        return 1
    head = args.head or subprocess.run(["git", "-C", saved["repo"], "rev-parse", "--short", "HEAD"],
                                       capture_output=True, text=True, check=True).stdout.strip()
    code = task_pack.main(task_args(saved, head), prog="mandate task-pack")
    if code:
        return code
    marked = pins.mark_stale_file(pack, saved["spec"])
    if marked:
        print(f"Подписи тестов устарели, тело изменилось: помечено stale в {pins.PINS_FILE} — {marked}")
    # page берёт репозиторий из текущего каталога
    with contextlib.chdir(saved["repo"]):
        return page.main(page_args(saved, pack, head), prog="mandate page")


if __name__ == "__main__":
    sys.exit(main())
