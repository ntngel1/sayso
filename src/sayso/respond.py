import argparse
from datetime import datetime, timezone
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

import yaml

from sayso import rounds, serve, task_pack

RESPONDER = "sayso respond"
LOCK = "respond.lock"
LOG = "respond.log"
SESSION_FILE = "respond.yaml"
DEFAULT_TIMEOUT = 3600


def now_text():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def task_prompt(inputs, number):
    return (f"Пришёл раунд {number} пакета {inputs}: разбери его по скиллу review-pack (раздел «Работа по пачкам»), "
            f"ответь файлом rounds/{number}-response.json и проверь `sayso rounds check --inputs {inputs} --round {number}`. "
            f"Отвечай только на этот раунд. Не жди следующих раундов — заверши ход.")


def settings_path(inputs):
    """Пакет задачи хранит id сессии в pack.yaml, остальные — в respond.yaml в каталоге пакета."""
    path = inputs / task_pack.PACK_ARGS
    return path if path.exists() else inputs / SESSION_FILE


def read_settings(inputs):
    path = settings_path(inputs)
    return (yaml.safe_load(path.read_text()) if path.exists() else None) or {}


def save_session(inputs, session):
    path = settings_path(inputs)
    path.write_text(yaml.safe_dump({**read_settings(inputs), "session": session}, allow_unicode=True, sort_keys=False, width=1000))


def repo_of(inputs):
    repo = read_settings(inputs).get("repo")
    if repo:
        return Path(repo)
    result = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=inputs, capture_output=True, text=True)
    if result.returncode != 0:
        raise ValueError(f"{inputs}: нет repo в pack.yaml и каталог не в git")
    return Path(result.stdout.strip())


def claude_command(inputs, number, options, session, fresh, repo):
    command = ["claude", "-p", task_prompt(inputs, number), "--session-id" if fresh else "--resume", session,
               "--permission-mode", options.permission_mode]
    if not inputs.is_relative_to(repo):
        command += ["--add-dir", str(inputs)]
    if options.plugin_dir:
        command += ["--plugin-dir", options.plugin_dir]
    # --allowedTools принимает несколько значений и съел бы следующий аргумент, поэтому он последний
    if options.allowed_tools:
        command += ["--allowedTools", options.allowed_tools]
    return command


def write_log(inputs, number, text):
    with (inputs / LOG).open("a") as log:
        log.write(f"[{now_text()}] раунд {number}: {text}\n")


def run_claude(inputs, number, options, run):
    session = read_settings(inputs).get("session")
    fresh = not session
    session = session or str(uuid.uuid4())
    try:
        repo = repo_of(inputs)
    except ValueError as error:
        return str(error)
    command = claude_command(inputs, number, options, session, fresh, repo)
    write_log(inputs, number, f"{'новая сессия' if fresh else 'продолжаю сессию'} {session}")
    try:
        result = run(command, cwd=repo, capture_output=True, text=True, timeout=options.timeout)
    except subprocess.TimeoutExpired:
        if fresh:
            save_session(inputs, session)
        return f"нет ответа за {options.timeout} с"
    except OSError as error:
        return f"не запустился claude: {error}"
    write_log(inputs, number, f"код {result.returncode}\n{result.stdout or ''}{result.stderr or ''}")
    if fresh and (result.returncode == 0 or response_path(inputs, number).exists()):
        save_session(inputs, session)
    if result.returncode != 0:
        tail = (result.stderr or result.stdout or "").strip().splitlines()[-1:] or [""]
        return f"claude завершился с кодом {result.returncode}: {tail[0]}"
    return None


def response_path(inputs, number):
    return rounds.rounds_dir(inputs) / f"{number}-response.json"


def failed_round(inputs):
    return (rounds.read_complete_json(inputs / serve.RESPOND_FAILURE) or {}).get("round")


def respond_round(inputs, number, options, run):
    try:
        error = run_claude(inputs, number, options, run)
    except KeyboardInterrupt:
        rounds.release_round(inputs, number)
        raise
    if error is None and not response_path(inputs, number).exists():
        error = f"ход завершён без rounds/{number}-response.json"
    if error:
        rounds.release_round(inputs, number)
        rounds.write_json(inputs / serve.RESPOND_FAILURE, {"round": number, "at": now_text(), "error": error})
        write_log(inputs, number, f"ошибка — {error}")
    return error


def respond_once(inputs, options, run=subprocess.run):
    """Берёт первый раунд без ответа, без живого захвата и не тот, на котором ответчик упал. Нет такого — None."""
    skipped = failed_round(inputs)
    for item in rounds.open_rounds(inputs):
        number = item["round"]
        if number == skipped or not rounds.claim_round(inputs, number, RESPONDER):
            continue
        print(f"раунд {number}: отвечаю…", flush=True)
        started = time.monotonic()
        error = respond_round(inputs, number, options, run)
        print(f"раунд {number}: ошибка — {error}" if error else f"раунд {number}: ответ готов за {time.monotonic() - started:.0f}с", flush=True)
        return number, error
    return None


def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def take_lock(inputs):
    path = inputs / LOCK
    try:
        holder = int(path.read_text().strip() or 0)
    except (FileNotFoundError, ValueError):
        holder = 0
    if holder and holder != os.getpid() and pid_alive(holder):
        return holder
    path.write_text(str(os.getpid()))
    return None


def drop_lock(inputs):
    path = inputs / LOCK
    if path.exists() and path.read_text().strip() == str(os.getpid()):
        path.unlink()


def watch(inputs, options, run=subprocess.run):
    while True:
        try:
            respond_once(inputs, options, run)
        except (OSError, ValueError, yaml.YAMLError) as error:
            print(f"Ответчик: {error}", flush=True)
        time.sleep(serve.WATCH_SECONDS)


def main(argv=None, prog=None, run=subprocess.run):
    parser = argparse.ArgumentParser(prog=prog, description="Фоновый ответчик: на каждый раунд без ответа продолжает сохранённую сессию Claude Code")
    parser.add_argument("--inputs", required=True, help="каталог пакета с rounds/")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--watch", action="store_true", help="каждые 5 с брать следующий раунд без ответа, по одному")
    mode.add_argument("--once", action="store_true", help="ответить на один раунд и выйти (по умолчанию); код 1, если ответчик упал")
    parser.add_argument("--permission-mode", default="acceptEdits", help="режим прав claude; без человека у терминала — с разрешёнными правками")
    parser.add_argument("--allowed-tools", default="", help="значение --allowedTools для claude, например \"Bash(sayso *) Bash(git *)\"")
    parser.add_argument("--plugin-dir", default="", help="каталог плагина sayso, если он не установлен у пользователя")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT, help="предел на один раунд, секунд")
    args = parser.parse_args(argv)
    inputs = Path(args.inputs).resolve()
    if not inputs.is_dir():
        print(f"Нет каталога пакета {inputs}")
        return 1
    holder = take_lock(inputs)
    if holder:
        print(f"Ответчик для {inputs} уже работает (pid {holder}); второй не запускаю")
        return 1
    try:
        if args.watch:
            print(f"Ответчик следит за {rounds.rounds_dir(inputs)}", flush=True)
            watch(inputs, args, run)
        done = respond_once(inputs, args, run)
        if done is None:
            print("Раундов без ответа и без захвата нет" + (f"; раунд {failed_round(inputs)} пропущен — удали {serve.RESPOND_FAILURE}, чтобы взять снова" if failed_round(inputs) else ""))
        return 1 if done and done[1] else 0
    except KeyboardInterrupt:
        return 0
    finally:
        drop_lock(inputs)


if __name__ == "__main__":
    sys.exit(main())
