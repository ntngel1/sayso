import argparse
import io
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile

import yaml

from sayso import approvals, config, effective, files as capability_files

PATH = re.compile(r"(?<![\w/])((?:[\w.-]+/)+[\w.-]*\w)", re.ASCII)
SUBJECT_LIMIT = 80
OUTSIDE_LIMIT = 80
ITEM_LIMIT = 40
SPEC_FILES = {"scenarios.yaml": "scenario", "decisions.yaml": "decision"}
GROUPS = ("добавлено:", "изменён текст:", "замещено:")
TEXT_FIELDS = {"scenario": ("title", "given", "when", "then"), "decision": ("title", "chosen", "options")}


def git(root, *args):
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True).stdout


def specs_at(root, ref, base="spec"):
    """{каталог: {id: (вид, пункт)}} из <base>/<каталог>/ на ref, не из рабочего дерева; spec/changes в capability не входит — это изменения в работе."""
    found, depth = {}, base.count("/") + 3
    paths = [path.split("/") for path in git(root, "ls-tree", "-r", "-z", "--name-only", ref, "--", f"{base}/").split("\0")]
    for parts in sorted((parts for parts in paths if len(parts) == depth and parts[-2] != "changes" and parts[-1] in SPEC_FILES),
                        key=lambda parts: (parts[-2], list(SPEC_FILES).index(parts[-1]))):
        name, file = parts[-2:]
        items = yaml.safe_load(git(root, "show", f"{ref}:{base}/{name}/{file}")) or []
        found.setdefault(name, {}).update({item["id"]: (SPEC_FILES[file], item) for item in items if isinstance(item, dict)})
    return found


def living_at(root, ref, own=None):
    """{capability: {id: (вид, пункт)}} действующей спеки на ref: spec/ ref выгружается во временный каталог и читается как рабочее дерево."""
    if not git(root, "ls-tree", "--name-only", ref, "--", "spec"):
        return {}
    archived = subprocess.run(["git", "archive", ref, "spec"], cwd=root, capture_output=True, check=True).stdout
    with tempfile.TemporaryDirectory() as folder:
        with tarfile.open(fileobj=io.BytesIO(archived)) as tar:
            tar.extractall(folder, filter="data")
        spec = effective.read(Path(folder) / "spec", own)
    return {name: {item["id"]: (kind, item) for kind in ("scenario", "decision") for item in items[kind]}
            for name, items in spec.items() if items["scenario"] or items["decision"]}


def item_line(item_id, item):
    return f"    {item_id} {item.get('title') or ''}".rstrip()


def text_of(kind, item):
    return {field: item.get(field) for field in TEXT_FIELDS[kind]}


def spec_changes(old, new):
    """[(группа, строка)] по пунктам новой базы: добавленные, с изменённым текстом, получившие superseded_by."""
    changes = []
    for item_id, (kind, item) in new.items():
        before = old.get(item_id, (None, None))[1]
        if before is None:
            changes.append(("добавлено:", item_line(item_id, item)))
            continue
        if text_of(kind, before) != text_of(kind, item):
            changes.append(("изменён текст:", item_line(item_id, item)))
        if item.get("superseded_by") and not before.get("superseded_by"):
            changes.append(("замещено:", f"{item_line(item_id, item)} — замещён {item['superseded_by']}"))
    return changes


def tail(total):
    return [f"    … и ещё {total - ITEM_LIMIT}"] if total > ITEM_LIMIT else []


def capability_diff(name, old, new, mark):
    if old is None:
        counts = [sum(kind == wanted for kind, _ in new.values()) for wanted in ("scenario", "decision")]
        lines = [item_line(item_id, item) for item_id, (_, item) in new.items()]
        return [f"### {name} — новая{mark}", f"сценариев: {counts[0]}, решений: {counts[1]}", *lines[:ITEM_LIMIT], *tail(len(lines))]
    changes = spec_changes(old, new)
    if not changes:
        return []
    lines = [f"### {name}{mark}"]
    for group in GROUPS:
        found = [line for entry, line in changes if entry == group]
        lines += [group, *found[:ITEM_LIMIT], *tail(len(found))] if found else []
    return lines


def spec_section(root, change, old, new, own=None):
    """Действующая спека всех capability новой базы, а не только из touches: чужая фича приносит новую capability, даже не задев наших файлов.
    Влитая задача входит в неё из своей папки, как при чтении, — без archive."""
    before, after, listed = living_at(root, old, own), living_at(root, new, own), set(capability_files.touches_names(change))
    lines = ["## capability-спеки между базами"]
    if not after:
        return [*lines, "нет данных: спек capability нет"]
    for name, items in after.items():
        lines += capability_diff(name, before.get(name), items, " (в touches)" if name in listed else "")
    return lines if len(lines) > 1 else [*lines, "нет"]


def changes_section(root, own, old, new):
    """Папки чужих задач как есть, с неподписанным: новые и изменённые между базами — то, что пришло с новой базой."""
    before, after = ({name: items for name, items in specs_at(root, ref, "spec/changes").items() if name != own} for ref in (old, new))
    lines = ["## спеки изменений других задач между базами"]
    for name, items in after.items():
        lines += capability_diff(name, before.get(name), items, "")
    lines += [f"### {name} — нет в новой базе (сжата archive или удалена)" for name in before if name not in after]
    return lines if len(lines) > 1 else [*lines, "нет"]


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


def capability_section(spec_root, change, files, own=None):
    """Файлы capability из touches по files.yaml действующей спеки — шире строк touches: capability помнит все файлы прошлых задач."""
    lines, listed, known = ["## capability по files.yaml ∩ master после базы"], set(), capability_files.capabilities(spec_root, own)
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


def report(root, change, old, new, branch=None, own=None):
    commits = master_commits(root, old, new)
    files = by_file(commits)
    touches = touched_paths(change) & files.keys()
    section, owned = capability_section(Path(root) / "spec", change, files, own)
    lines = [*spec_section(root, change, old, new, own), "", *changes_section(root, own, old, new), "", *file_section("touches ∩ master после базы", touches, files), "", *section]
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
    text = report(root, approvals.load_draft(args.draft)["change"], args.old_base, args.new_base, args.branch,
                  Path(args.draft).resolve().name)
    if args.out:
        Path(args.out).write_text(text)
        print(f"Отчёт пересечения: {args.out}")
    else:
        print(text, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
