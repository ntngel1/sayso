import argparse
import json
from pathlib import Path
import re
import subprocess
import sys

import yaml

from sayso import adapters, approvals, config, effective, task_pack, validate

FILES = "files.yaml"
NOT_CODE = ("spec/", "docs/", "local/")
CAPABILITY = re.compile(r"^\s*([\w.-]+):(?:\s|$)")


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout


def main_branch(repo, local=False):
    """Основная ветка: origin/HEAD, иначе origin/master или origin/main; с local — ещё локальные master и main."""
    remote_head = subprocess.run(["git", "-C", str(repo), "symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD"], capture_output=True, text=True)
    if remote_head.returncode == 0:
        return remote_head.stdout.strip()
    names = [f"refs/remotes/{name}" for name in ("origin/master", "origin/main")] + (["refs/heads/master", "refs/heads/main"] if local else [])
    return next((name.split("/", 2)[2] for name in names
                 if subprocess.run(["git", "-C", str(repo), "rev-parse", "-q", "--verify", name], capture_output=True).returncode == 0), None)


def changed(repo, base, head="HEAD"):
    """Удалённые файлы не берутся: capability не владеет тем, чего больше нет."""
    return set(git(repo, "diff", "--name-only", "--diff-filter=d", f"{base}...{head}").split())


def read(folder):
    path = Path(folder) / FILES
    return list((yaml.safe_load(path.read_text()) or {}).get("files") or []) if path.exists() else None


def write(folder, paths):
    """Тот же список не переписывается: serve --watch пересобирает пакет по времени изменения файлов спеки."""
    path, text = Path(folder) / FILES, yaml.safe_dump({"files": sorted(set(paths))}, allow_unicode=True, width=1000)
    if path.exists() and path.read_text() == text:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def capabilities(spec_root, own=None):
    """{capability: [файлы]} действующей спеки: сжатые spec/<capability>/files.yaml и влитые задачи, кроме своей."""
    return effective.capability_files(spec_root, own)


def touches_names(change):
    """Capability из touches — ключ до двоеточия: `- refunds: …` YAML читает словарём, строку в кавычках — строкой.
    Строка без одного слова перед «: » — свободный текст вроде `возврат (app/Refund.scala:10)`, capability в ней нет."""
    names = []
    for entry in change.get("touches") or []:
        if isinstance(entry, dict):
            names += [str(key).strip() for key in entry]
        elif CAPABILITY.match(str(entry)):
            names.append(CAPABILITY.match(str(entry)).group(1))
    return list(dict.fromkeys(names))


def task_files(repo, base, settings, tests, head="HEAD", primary=None):
    """Код задачи без спеки, документов, local/ и тестов — плюс файлы тестов подписанных сценариев, найденные адаптером."""
    test_re = validate.test_path(settings)
    code = {path for path in changed(repo, base, head) if not path.startswith(NOT_CODE) and not test_re.search(path)}
    if not settings["test_index"]:
        return code
    adapter = adapters.load(settings["test_index"])
    found = (task_pack.locate_test(adapter, repo, {}, test, primary) for test in tests if isinstance(test, dict) and test.get("suite"))
    return code | {item["file"] for item in found if item}


def touched(repo, change, base, head="HEAD", own=None):
    diff, listed = changed(repo, base, head), set(touches_names(change))
    found = []
    for name, paths in capabilities(Path(repo) / "spec", own).items():
        hit = sorted(set(paths) & diff)
        if hit:
            found.append({"name": name, "files": hit, "in_touches": name in listed})
    return found


def option_text(decision):
    chosen = decision.get("chosen")
    if chosen == "own":
        return approvals.flat(decision.get("own") or decision.get("note"))
    return next((approvals.flat(option.get("text")) for option in decision.get("options") or [] if option.get("id") == chosen), "")


def rule_entry(decision):
    entry = {"id": decision.get("id"), "title": approvals.flat(decision.get("title")), "chosen": decision.get("chosen"), "text": option_text(decision)}
    return {**entry, "note": approvals.flat(decision["note"])} if decision.get("note") else entry


def rules(repo, paths):
    """Правила и подписанные решения capability, которой принадлежит хоть один из путей; замещённые не действуют."""
    wanted, found, spec = set(paths), [], effective.read(Path(repo) / "spec")
    for name, files in capabilities(Path(repo) / "spec").items():
        if not wanted & set(files):
            continue
        decisions = [item for item in spec.get(name, {}).get("decision", []) if not item.get("superseded_by")]
        ruled = [rule_entry(item) for item in decisions if item.get("kind") == "rule"]
        signed = [rule_entry(item) for item in decisions if item.get("kind") != "rule" and item.get("signed")]
        if ruled or signed:
            found.append({"name": name, "rules": ruled, "decisions": signed})
    return found


def relative(repo, path):
    path = Path(path)
    return path.resolve().relative_to(Path(repo).resolve()).as_posix() if path.is_absolute() else path.as_posix()


def touched_main(args):
    repo = Path(args.repo) if args.repo else config.repo_root()
    change = approvals.load_draft(args.spec)["change"]
    base = args.base or change.get("base")
    if not base:
        print("files: нет base ни в change.yaml, ни в --base", file=sys.stderr)
        return 2
    found = touched(repo, change, base, args.head, Path(args.spec).resolve().name)
    if args.json:
        print(json.dumps({"capabilities": found}, ensure_ascii=False, indent=1))
        return 0
    for item in found:
        print(f"{item['name']}: задето файлов {len(item['files'])}{'' if item['in_touches'] else ' — вне touches'}")
        print("\n".join(f"  {path}" for path in item["files"]))
    if not found:
        print("Файлы capability не задеты")
    return 0


def line(entry):
    note = f" (note: {entry['note']})" if entry.get("note") else ""
    return f"    {entry['id']} {entry['title']} — {entry['chosen'] or '?'}: {entry['text']}{note}"


def rules_main(args):
    repo = Path(args.repo) if args.repo else config.repo_root()
    found = rules(repo, [relative(repo, path) for path in args.paths])
    if args.json:
        print(json.dumps({"capabilities": found}, ensure_ascii=False, indent=1))
        return 0
    for item in found:
        print(f"{item['name']}:")
        for title, key in (("Правила", "rules"), ("Решения", "decisions")):
            if item[key]:
                print("\n".join([f"  {title}:", *map(line, item[key])]))
    if not found:
        print("Правил нет")
    return 0


def main(argv=None, prog=None):
    parser = argparse.ArgumentParser(prog=prog, description="Файлы capability действующей спеки: что задел diff и какие правила действуют на файл")
    commands = parser.add_subparsers(dest="command", required=True)
    touched_parser = commands.add_parser("touched", help="diff base...head ∩ файлы capability; capability вне touches черновика помечена")
    touched_parser.add_argument("--spec", required=True, help="каталог черновика spec/changes/KO-<n>")
    touched_parser.add_argument("--base", help="база; по умолчанию base из change.yaml")
    touched_parser.add_argument("--head", default="HEAD")
    rules_parser = commands.add_parser("rules", help="правила и подписанные решения capability, которой принадлежат файлы")
    rules_parser.add_argument("paths", nargs="+", help="пути относительно корня репозитория")
    for command in (touched_parser, rules_parser):
        command.add_argument("--repo", help="worktree; по умолчанию текущий репозиторий")
        command.add_argument("--json", action="store_true", help="результат JSON в stdout вместо текста")
    args = parser.parse_args(argv)
    try:
        return touched_main(args) if args.command == "touched" else rules_main(args)
    except (OSError, ValueError, yaml.YAMLError, subprocess.CalledProcessError) as error:
        print(f"files: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
