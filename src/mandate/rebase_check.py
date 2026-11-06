import argparse
from pathlib import Path
import re
import subprocess
import sys

from mandate import approvals, config, files as capability_files

PATH = re.compile(r"(?<![\w/])((?:[\w.-]+/)+[\w.-]*\w)", re.ASCII)
SUBJECT_LIMIT = 80
OUTSIDE_LIMIT = 80


def git(root, *args):
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True).stdout


def touched_paths(change):
    """Пути из строк touches; лишние совпадения вроде маршрутов API безвредны — они не пересекутся с файлами master."""
    return set(PATH.findall("\n".join(str(entry) for entry in change.get("touches") or [])))


def master_commits(root, old, new):
    """Коммиты old..new с изменёнными файлами, от новых к старым: [(«sha subject», [файлы])]."""
    commits = []
    for line in git(root, "log", "--format=%x00%h %s", "--name-only", f"{old}..{new}").split("\n"):
        if line.startswith("\0"):
            commits.append((line[1:], []))
        elif line.strip() and commits:
            commits[-1][1].append(line.strip())
    return commits


def short(commit):
    sha, _, subject = commit.partition(" ")
    return f"{sha} {subject[:SUBJECT_LIMIT]}"


def by_file(commits):
    files = {}
    for commit, paths in commits:
        for path in paths:
            files.setdefault(path, []).append(commit)
    return files


def file_section(title, paths, files):
    lines = [f"## {title}"]
    for path in sorted(paths):
        lines += [path, *[f"    {short(commit)}" for commit in files[path]]]
    return lines if paths else [*lines, "нет"]


def capability_section(spec_root, change, files):
    """Файлы capability из touches по их files.yaml — шире строк touches: capability помнит все файлы прошлых задач."""
    lines, listed, known = ["## capability по files.yaml ∩ master после базы"], set(), capability_files.capabilities(spec_root)
    for name in capability_files.touches_names(change):
        lines.append(f"### {name}")
        if name not in known:
            lines.append("нет данных: files.yaml нет")
            continue
        hit = sorted(set(known[name]) & files.keys())
        listed |= set(hit)
        lines += [line for path in hit for line in (path, *[f"    {short(commit)}" for commit in files[path]])] or ["нет"]
    return (lines if len(lines) > 1 else [*lines, "нет"]), listed


def outside_section(commits, listed):
    lines = []
    for commit, paths in commits:
        rest = [path for path in paths if path not in listed]
        if rest:
            lines += [short(commit), *[f"    {path}" for path in rest]]
    if len(lines) > OUTSIDE_LIMIT:
        lines = [*lines[:OUTSIDE_LIMIT], f"… и ещё строк: {len(lines) - OUTSIDE_LIMIT}"]
    return ["## master после базы вне спеки и ветки, по коммитам", *(lines or ["нет"])]


def report(root, change, old, new, branch=None):
    commits = master_commits(root, old, new)
    files = by_file(commits)
    touches = touched_paths(change) & files.keys()
    section, owned = capability_section(Path(root) / "spec", change, files)
    lines = [*file_section("touches ∩ master после базы", touches, files), "", *section]
    listed = touches | owned
    if branch:
        branch_files = set(git(root, "diff", "--name-only", f"{old}..{branch}").split()) & files.keys()
        lines += ["", *file_section("файлы ветки ∩ master после базы (конфликт или взаимодействие при ребейзе)", branch_files, files)]
        listed |= branch_files
    return "\n".join([*lines, "", *outside_section(commits, listed)]) + "\n"


def main(argv=None, prog=None):
    parser = argparse.ArgumentParser(prog=prog, description="Пересечение черновика спеки и ветки с коммитами master после базы — вход помощника rebase")
    parser.add_argument("--draft", required=True, help="каталог черновика с change.yaml")
    parser.add_argument("--old-base", required=True, help="база, от которой составлена спека")
    parser.add_argument("--new-base", required=True, help="новая база, например origin/master")
    parser.add_argument("--root", help="репозиторий проекта; по умолчанию текущий")
    parser.add_argument("--branch", help="ветка реализации: её файлы тоже пересекаются с master")
    parser.add_argument("--out", help="файл отчёта; по умолчанию stdout")
    args = parser.parse_args(argv)
    root = Path(args.root) if args.root else config.repo_root()
    text = report(root, approvals.load_draft(args.draft)["change"], args.old_base, args.new_base, args.branch)
    if args.out:
        Path(args.out).write_text(text)
        print(f"Отчёт пересечения: {args.out}")
    else:
        print(text, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
