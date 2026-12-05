import argparse
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from sayso.hooks.guard_approvals import PROTECTED


def git(repo, *args):
    result = subprocess.run(["git", "-C", repo, *args], capture_output=True)
    if result.returncode:
        raise ValueError(os.fsdecode(result.stdout + result.stderr).strip() or f"git {args[0]}: {result.returncode}")
    return result.stdout


def revision(repo, ref):
    return git(repo, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode().strip()


def ready(repo):
    for marker in ("rebase-apply", "rebase-merge", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "sequencer"):
        if Path(os.fsdecode(git(repo, "rev-parse", "--path-format=absolute", "--git-path", marker)).strip()).exists():
            raise ValueError("Сначала заверши текущую операцию Git.")
    if git(repo, "status", "--porcelain", "-z", "--untracked-files=normal"):
        raise ValueError("Для ребейза нужна чистая рабочая копия.")
    if any(row[:1] != b"H" for row in git(repo, "ls-files", "-v", "-z").split(b"\0") if row):
        raise ValueError("В индексе есть скрытые или нестандартные записи.")


def protected_tree(repo, commit):
    entries = {}
    for record in git(repo, "ls-tree", "-rz", commit).split(b"\0"):
        if record:
            mode_blob, path = record.split(b"\t", 1)
            if any(os.fsdecode(part) in PROTECTED for part in path.split(b"/")):
                entries[path] = mode_blob
    return entries


def run(upstream, check):
    repo = Path(os.fsdecode(git(".", "rev-parse", "--show-toplevel")).strip())
    ready(repo)
    branch = git(repo, "symbolic-ref", "HEAD").decode().strip()
    start, base = revision(repo, "HEAD"), revision(repo, upstream)
    with tempfile.TemporaryDirectory() as temp:
        git(temp, "init", "-q")
        for key in ("user.name", "user.email"):
            result = subprocess.run(["git", "-C", repo, "config", "--get", key], capture_output=True)
            if result.returncode == 0:
                git(temp, "config", key, os.fsdecode(result.stdout).rstrip("\n"))
        git(temp, "fetch", "--no-tags", str(repo), start, base)
        git(temp, "checkout", "--detach", start)
        git(temp, "rebase", "--rebase-merges", base)
        end = revision(temp, "HEAD")
        before, after = protected_tree(temp, start), protected_tree(temp, end)
        changed = sorted(os.fsdecode(p) for p in before.keys() | after.keys() if before.get(p) != after.get(p))
        if changed:
            raise ValueError("Ребейз меняет защищённые файлы: " + ", ".join(changed))
        for raw in git(temp, "diff", "--no-renames", "--diff-filter=A", "--name-only", "-z", start, end).split(b"\0"):
            if raw:
                path = repo / os.fsdecode(raw)
                if os.path.lexists(path):
                    raise ValueError(f"На новом пути уже есть локальный файл или каталог: {path}")
        ready(repo)
        if (git(repo, "symbolic-ref", "HEAD").decode().strip() != branch
                or revision(repo, "HEAD") != start or revision(repo, upstream) != base):
            raise ValueError("Ветка или база изменилась во время проверки.")
        if not check and start != end:
            hook = os.fsdecode(git(repo, "rev-parse", "--path-format=absolute", "--git-path", "hooks/push-to-checkout")).strip()
            if os.access(hook, os.X_OK):
                raise ValueError("Обновлением рабочей копии управляет push-to-checkout; результат нельзя гарантировать.")
            git(temp, "push", "--receive-pack=git -c receive.denyCurrentBranch=updateInstead receive-pack",
                f"--force-with-lease={branch}:{start}", str(repo), f"{end}:{branch}")
        print(f"{'Проверен' if check else 'Готов'} ребейз {branch} на {base[:12]}: {end[:12]}. Защищённые файлы совпадают.")


def main(argv=None, prog=None):
    parser = argparse.ArgumentParser(prog=prog)
    parser.add_argument("upstream")
    parser.add_argument("--check", action="store_true", help="только проверить результат в отдельной копии")
    args = parser.parse_args(argv)
    try:
        run(args.upstream, args.check)
    except (OSError, ValueError) as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0
