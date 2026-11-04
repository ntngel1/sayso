import argparse
from collections import deque
import datetime
import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time

from mandate import adapters, config


def git(root, *args):
    return subprocess.check_output(["git", *args], cwd=root)


def timestamp():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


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


def test_command(template, mutation):
    return template.format(module=mutation["module"], tests=" ".join(mutation["tests"]))


def copy_working_changes(root, worktree):
    changed = git(root, "diff", "--no-ext-diff", "--no-renames", "--name-only", "HEAD").decode().splitlines()
    changed += git(root, "ls-files", "--others", "--exclude-standard").decode().splitlines()
    for path in sorted(set(changed)):
        source, target = root / path, worktree / path
        if source.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
        elif target.exists():
            target.unlink()


def stop_process(process):
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()


def run_step(root, run_dir, name, command, timeout):
    log_path = run_dir / f"{name}.log"
    step = {"name": name, "command": command, "started_at": timestamp(), "log": str(log_path)}
    print(f"Запуск: {command}\nЛог: {log_path}", flush=True)
    with log_path.open("w") as log:
        try:
            process = subprocess.Popen(["/bin/sh", "-c", command], cwd=root, stdout=log, stderr=subprocess.STDOUT,
                                       start_new_session=True)
        except OSError as error:
            log.write(str(error) + "\n")
            step["exit_code"] = 127
        else:
            try:
                step["exit_code"] = process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                stop_process(process)
                step.update(exit_code=124, reason="timeout")
            except KeyboardInterrupt:
                stop_process(process)
                step.update(exit_code=130, reason="interrupted")
    step["finished_at"] = timestamp()
    with log_path.open(errors="replace") as log:
        print("".join(deque(log, maxlen=30)), end="", flush=True)
    print(f"Код завершения: {step['exit_code']}", flush=True)
    return step


def describe(result):
    if result.get("incomplete"):
        return f"{result['status']}, прогон оборван"
    if result.get("reason"):
        return f"{result['status']}: {result['reason']}"
    return result["status"]


def main(argv=None, prog=None):
    parser = argparse.ArgumentParser(prog=prog, description="Ломает по одному правилу в коде и проверяет, что тесты это замечают")
    parser.add_argument("--mutations", required=True, help="JSON со списком мутаций (формат — в SKILL.md review-pack)")
    parser.add_argument("--timeout", type=int, default=1800, help="таймаут одного прогона в секундах")
    parser.add_argument("--head", help="проверяемый коммит; без него — рабочее дерево с незакоммиченными правками")
    config.add_argument(parser)
    args = parser.parse_args(argv)
    root = config.repo_root()
    settings = config.load(args.config, root)
    if not settings["test_command"]:
        print("В конфиге проекта не задан test_command — нечем прогонять тесты", file=sys.stderr)
        return 2
    adapter = adapters.load(settings["test_index"])
    mutations = load(args.mutations)
    lock_path = Path(settings["lock_file"].format(uid=os.getuid()))
    with lock_path.open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(f"Другой прогон уже выполняется; дождись его завершения. Блокировка: {lock_path}", file=sys.stderr)
            return 75
        run_dir = root / settings["runs_dir"] / f"{time.time_ns()}-{os.getpid()}-mutations"
        run_dir.mkdir(parents=True)
        worktree = Path(tempfile.mkdtemp(prefix="mandate-mutations-"))
        head = git(root, "rev-parse", args.head or "HEAD").decode().strip()
        git(root, "worktree", "add", "--detach", str(worktree), head)
        dirty = not args.head and bool(git(root, "status", "--porcelain", "--untracked-files=no").strip())
        results = []
        try:
            if not args.head:
                copy_working_changes(root, worktree)
            if settings["compile_command"]:
                compile_step = run_step(worktree, run_dir, "compile", settings["compile_command"], args.timeout)
                if compile_step["exit_code"] != 0:
                    print("Исходный код не компилируется — мутации бессмысленны", file=sys.stderr)
                    return 2
            for mutation in mutations:
                original = apply(worktree, mutation)
                try:
                    step = run_step(worktree, run_dir, mutation["id"], test_command(settings["test_command"], mutation), args.timeout)
                finally:
                    (worktree / mutation["file"]).write_text(original)
                log_text = Path(step["log"]).read_text(errors="replace")
                results.append({**mutation, **adapter.verdict(log_text, step["exit_code"], mutation["module"]),
                                "killers": adapter.killers(log_text)[:8]})
                (run_dir / "mutations.json").write_text(json.dumps({"head": head, "dirty": dirty, "items": results}, ensure_ascii=False, indent=1))
                if step["exit_code"] in (124, 130):
                    return step["exit_code"]
        finally:
            if settings["cleanup_command"]:
                run_step(worktree, run_dir, "cleanup", settings["cleanup_command"], 120)
            git(root, "worktree", "remove", "--force", str(worktree))
    for result in results:
        print(f"{result['id']}: {describe(result)} (упало {result['failed']}, прошло {result['passed']}) — {result['claim']}")
    survived = [result for result in results if result["status"] != "killed"]
    print(f"Мутаций: {len(results)}, пойманы тестами: {len(results) - len(survived)}. Результат: {run_dir / 'mutations.json'}")
    return 1 if survived else 0


if __name__ == "__main__":
    sys.exit(main())
