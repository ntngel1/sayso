import argparse
from pathlib import Path
import re
import subprocess
import sys

from sayso import config, mutations_plan


def git(root, *args):
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True).stdout


def commits(root, base, tip):
    """[(sha, (время автора, тема))] диапазона base..tip: перенос меняет sha, но не автора, его время и тему."""
    rows = [line.split(" ", 2) for line in git(root, "log", "--format=%H %at %s", f"{base}..{tip}").splitlines()]
    return [(row[0], (row[1], row[2] if len(row) > 2 else "")) for row in rows]


def mapping(root, old, new):
    base = git(root, "merge-base", old, new).strip()
    moved = {}
    for sha, key in commits(root, base, new):
        moved.setdefault(key, []).append(sha)
    return {sha: moved[key][0] for sha, key in commits(root, base, old) if len(moved.get(key, [])) == 1}


def journal_commits(journal):
    return {str(commit) for entry in journal if isinstance(entry, dict) for commit in entry.get("commits") or []}


def remap(text, wanted, pairs):
    """Журнал правится в тексте, чтобы не потерять порядок полей и заметки; sha заменяется той же длины."""
    lost = []
    for commit in sorted(wanted):
        found = [new for old, new in pairs.items() if old.startswith(commit)]
        if len(found) != 1:
            lost.append(commit)
            continue
        text = re.sub(rf"(?<![0-9a-f]){commit}(?![0-9a-f])", found[0][:len(commit)], text)
    return text, lost


def main(argv=None, prog=None):
    parser = argparse.ArgumentParser(prog=prog, description="Коммиты журнала исполнителя после переноса ветки: старые sha — на новые по времени автора и теме")
    parser.add_argument("--journal", required=True, help="journal.yaml исполнителя")
    parser.add_argument("--old", required=True, help="конец ветки до переноса: sha или ref, оставленный перед ребейзом")
    parser.add_argument("--new", default="HEAD", help="конец ветки после переноса; по умолчанию HEAD")
    parser.add_argument("--root", help="репозиторий проекта; по умолчанию текущий")
    args = parser.parse_args(argv)
    root = Path(args.root) if args.root else config.repo_root()
    path = Path(args.journal)
    wanted = journal_commits(mutations_plan.load_journal(path))
    current = {sha for sha, _ in commits(root, git(root, "merge-base", args.old, args.new).strip(), args.new)}
    wanted = {commit for commit in wanted if not any(sha.startswith(commit) for sha in current)}
    text, lost = remap(path.read_text(), wanted, mapping(root, args.old, args.new))
    path.write_text(text)
    for commit in lost:
        print(f"Без пары: {commit}: в перенесённой ветке нет ровно одного коммита с тем же временем автора и темой")
    print(f"Переписано коммитов: {len(wanted) - len(lost)}, без пары: {len(lost)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
