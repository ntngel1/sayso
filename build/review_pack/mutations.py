#!/usr/bin/env python3
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_sensitivity import changed_files, prepare  # noqa: E402
from verify import git, java_environment, run_step  # noqa: E402

SUCCEEDED = re.compile(r"Tests: succeeded (\d+), failed (\d+)")
FAILED_TEST = re.compile(r"^\[info\] - (?:should |must )?(.+?) \*\*\* FAILED \*\*\*", re.M)
COMPILE_ERROR = re.compile(r"Compilation failed|^\[error\] .+\.scala:\d+:\d+", re.M)


def load(path):
    mutations = json.loads(Path(path).read_text())
    for mutation in mutations:
        missing = {"id", "claim", "file", "old", "new", "module", "tests"} - mutation.keys()
        if missing:
            raise ValueError(f"мутация {mutation.get('id', '?')}: нет полей {sorted(missing)}")
    return mutations


def apply(worktree, mutation):
    target = worktree / mutation["file"]
    original = target.read_text()
    occurrence = mutation.get("occurrence", 1)
    position = -1
    for _ in range(occurrence):
        position = original.find(mutation["old"], position + 1)
        if position < 0:
            raise ValueError(f"мутация {mutation['id']}: фрагмент №{occurrence} не найден в {mutation['file']}")
    target.write_text(original[:position] + mutation["new"] + original[position + len(mutation["old"]):])
    return original


def verdict(log_text):
    counts = [(int(ok), int(failed)) for ok, failed in SUCCEEDED.findall(log_text)]
    failed = sum(failed for _, failed in counts)
    if failed:
        return "killed", failed, sum(ok for ok, _ in counts)
    if COMPILE_ERROR.search(log_text):
        return "broken", 0, 0
    if not counts:
        return "no-tests", 0, 0
    return "survived", 0, sum(ok for ok, _ in counts)


def main():
    parser = argparse.ArgumentParser(description="Ломает по одному правилу в коде и проверяет, что тесты это замечают")
    parser.add_argument("--mutations", required=True, help="JSON со списком мутаций (формат — в SKILL.md review-pack)")
    parser.add_argument("--timeout", type=int, default=1800, help="таймаут одного прогона sbt в секундах")
    parser.add_argument("--head", help="проверяемый коммит; без него — рабочее дерево с незакоммиченными правками")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    mutations = load(args.mutations)
    lock_path = Path("/tmp") / f"online-verify-{os.getuid()}.lock"
    with lock_path.open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(f"Другой прогон online уже выполняется; дождись его завершения. Блокировка: {lock_path}", file=sys.stderr)
            return 75
        run_dir = root / "local" / "verification" / f"{time.time_ns()}-{os.getpid()}-mutations"
        run_dir.mkdir(parents=True)
        worktree = Path(tempfile.mkdtemp(prefix="online-mutations-"))
        head = git(root, "rev-parse", args.head or "HEAD").decode().strip()
        git(root, "worktree", "add", "--detach", str(worktree), head)
        dirty = not args.head and bool(git(root, "status", "--porcelain", "--untracked-files=no").strip())
        env = java_environment()
        results = []
        try:
            if not args.head:
                prepare(root, worktree, "HEAD", changed_files(root, "HEAD"), [])
            compile_step = run_step(worktree, run_dir, "compile", ["sbt", "--client", "Test/compile"], env, args.timeout)
            if compile_step["exit_code"] != 0:
                print("Исходный код не компилируется — мутации бессмысленны", file=sys.stderr)
                return 2
            for mutation in mutations:
                original = apply(worktree, mutation)
                command = ["sbt", "--client", f"{mutation['module']}/testOnly {' '.join(mutation['tests'])}"]
                try:
                    step = run_step(worktree, run_dir, mutation["id"], command, env, args.timeout)
                finally:
                    (worktree / mutation["file"]).write_text(original)
                log_text = Path(step["log"]).read_text(errors="replace")
                status, failed, passed = verdict(log_text)
                results.append({**mutation, "status": status, "failed": failed, "passed": passed,
                                "killers": FAILED_TEST.findall(log_text)[:8]})
                (run_dir / "mutations.json").write_text(json.dumps({"head": head, "dirty": dirty, "items": results}, ensure_ascii=False, indent=1))
                if step["exit_code"] in (124, 130):
                    return step["exit_code"]
        finally:
            run_step(worktree, run_dir, "shutdown", ["sbt", "--client", "shutdown"], env, 120)
            git(root, "worktree", "remove", "--force", str(worktree))
    for result in results:
        print(f"{result['id']}: {result['status']} (упало {result['failed']}, прошло {result['passed']}) — {result['claim']}")
    survived = [result for result in results if result["status"] != "killed"]
    print(f"Мутаций: {len(results)}, пойманы тестами: {len(results) - len(survived)}. Результат: {run_dir / 'mutations.json'}")
    return 1 if survived else 0


if __name__ == "__main__":
    sys.exit(main())
