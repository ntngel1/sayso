import argparse
import functools
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time
import uuid

import yaml

from sayso import rounds, serve, task_pack

RESPONDER = "sayso respond"
LOCK = "respond.lock"
LOG = "respond.log"
PROGRESS = "respond-progress.json"
RECENT = 6
SESSION_FILE = "respond.yaml"
OPTIONS_FILE = "respond.json"
DENIED = "respond-denied.json"
SEGMENTS = re.compile(r"&&|\|\||;|\|")
ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
RULE = re.compile(r"[^\s,()]+(?:\([^)]*\))?")
RELOADED = ("allowed_tools", "timeout", "implement_timeout")
DEFAULTS = {"backend": "claude", "permission_mode": "acceptEdits", "allowed_tools": "", "plugin_dir": "", "timeout": 3600, "implement_timeout": 10800}
# claude -p иногда не выходит после последнего сообщения и держит очередь раундов до предела
LINGER, SILENCE = 60, 1200
CLAIM_SHUTDOWN_GRACE = 60


def now_text():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def task_prompt(inputs, number):
    """Сессия одна на все раунды, а скилл и контракты меняются между ними, поэтому каждый раунд начинается с их перечитывания."""
    request = rounds.read_complete_json(rounds.rounds_dir(inputs) / f"{number}-request.json") or {}
    section = "Работа по подписанному" if request.get("kind") == rounds.IMPLEMENT else "Работа по пачкам"
    return (f"Пришёл раунд {number} пакета {inputs}: заново прочитай скилл review-pack (раздел «{section}») и "
            f"references/drafter.md — они могли измениться с прошлого раунда, — и разбери раунд по ним, "
            f"ответь файлом rounds/{number}-response.json и проверь `sayso rounds check --inputs {inputs} --round {number}`. "
            f"Отвечай только на этот раунд. Не жди следующих раундов — заверши ход.")


def settings_path(inputs):
    """Пакет задачи хранит id сессии в pack.yaml, остальные — в respond.yaml в каталоге пакета."""
    path = inputs / task_pack.PACK_ARGS
    return path if path.exists() else inputs / SESSION_FILE


def read_settings(inputs):
    path = settings_path(inputs)
    return (yaml.safe_load(path.read_text()) if path.exists() else None) or {}


def save_session(inputs, session, backend="claude"):
    path = settings_path(inputs)
    key = "codex_session" if backend == "codex" else "session"
    path.write_text(yaml.safe_dump({**read_settings(inputs), key: session, "respond_backend": backend}, allow_unicode=True, sort_keys=False, width=1000))


def enabled(inputs):
    return read_settings(inputs).get("respond") is not False


def repo_of(inputs):
    repo = read_settings(inputs).get("repo")
    if repo:
        return Path(repo)
    result = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=inputs, capture_output=True, text=True)
    if result.returncode != 0:
        raise ValueError(f"{inputs}: нет repo в pack.yaml и каталог не в git")
    return Path(result.stdout.strip())


@functools.cache
def installed_plugin_dir(run=subprocess.run):
    """Каталоги установленного плагина sayso: скилл читает свои `references/*.md`, а `claude -p` вне рабочих каталогов читать не даёт.
    У плагина из локальной папки два каталога — копия в кэше и исходная папка (`readFromFolder`), скилл читается из исходной."""
    try:
        listed = json.loads(run(["claude", "plugin", "list", "--json"], capture_output=True, text=True, timeout=30).stdout or "[]")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return ()
    ours = [plugin for plugin in listed if isinstance(plugin, dict) and str(plugin.get("id", "")).startswith("sayso@")]
    return tuple(dict.fromkeys(path for plugin in ours for path in (plugin.get("installPath"), plugin.get("readFromFolder")) if path))


def claude_command(inputs, number, options, session, fresh, repo, plugin_dir=None):
    command = ["claude", "-p", task_prompt(inputs, number), "--session-id" if fresh else "--resume", session,
               "--permission-mode", options.permission_mode, "--output-format", "stream-json", "--verbose"]
    if not inputs.is_relative_to(repo):
        command += ["--add-dir", str(inputs)]
    for path, _ in task_pack.repo_extras(read_settings(inputs).get("repo_extra")).values():
        command += ["--add-dir", path]
    plugins = (options.plugin_dir,) if options.plugin_dir else (installed_plugin_dir() if plugin_dir is None else plugin_dir)
    for plugin in plugins:
        command += ["--add-dir", plugin]
    if options.plugin_dir:
        command += ["--plugin-dir", options.plugin_dir]
    # --allowedTools принимает несколько значений и съел бы следующий аргумент, поэтому он последний
    if options.allowed_tools:
        command += ["--allowedTools", options.allowed_tools]
    return command


def codex_command(inputs, number, session, repo):
    command = ["codex", "exec", *(["resume", session] if session else []), "--json",
               "-c", 'approval_policy="never"', "-c", 'sandbox_mode="workspace-write"']
    writable = ([str(inputs)] if not inputs.is_relative_to(repo) else [])
    writable += [path for path, _ in task_pack.repo_extras(read_settings(inputs).get("repo_extra")).values()]
    if writable:
        command += ["-c", f"sandbox_workspace_write.writable_roots={json.dumps(writable)}"]
    return [*command, task_prompt(inputs, number)]


def write_log(inputs, number, text):
    with (inputs / LOG).open("a") as log:
        log.write(f"[{now_text()}] раунд {number}: {text}\n")


def response_path(inputs, number):
    return rounds.rounds_dir(inputs) / f"{number}-response.json"


def tool_action(name, data):
    data = data if isinstance(data, dict) else {}
    if name == "Read":
        return f"читает {Path(str(data.get('file_path', ''))).name}"
    if name in ("Edit", "Write", "MultiEdit"):
        return f"правит {Path(str(data.get('file_path', ''))).name}"
    if name in ("Grep", "Glob"):
        return f"ищет {data.get('pattern', '')}"
    if name == "Bash":
        return f"запускает {' '.join(str(data.get('command', '')).split())[:70]}"
    if name in ("Agent", "Task"):
        return f"запустил помощника: {data.get('description', '')}"
    if name == "Skill":
        return f"скилл {data.get('skill', '')}"
    return name


def event_actions(event):
    """Действия из сообщения ассистента stream-json: вызовы инструментов, а текст — одним «пишет…», если вызовов нет."""
    item = event.get("item") or {}
    if event.get("type") == "item.started" and item.get("type") == "command_execution":
        return [tool_action("Bash", item)]
    if event.get("type") == "item.completed":
        if item.get("type") == "file_change":
            return [f"правит {Path(change.get('path', '')).name}" for change in item.get("changes") or []]
        if item.get("type") == "agent_message":
            return ["пишет…"]
    content = (event.get("message") or {}).get("content") if event.get("type") == "assistant" else None
    blocks = [block for block in content if isinstance(block, dict)] if isinstance(content, list) else []
    tools = [tool_action(block.get("name", ""), block.get("input")) for block in blocks if block.get("type") == "tool_use"]
    return tools or (["пишет…"] if any(block.get("type") == "text" for block in blocks) else [])


def parse_events(text):
    events = []
    for line in text.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def read_output(job, start=0):
    """Читает вывод через pread: смещение файла общее с claude, и seek сдвинул бы место, куда он пишет."""
    fd, chunks = job["output"].fileno(), []
    while chunk := os.pread(fd, 1 << 20, start):
        chunks.append(chunk)
        start += len(chunk)
    return b"".join(chunks)


def follow(job):
    """Дочитывает целые строки, дописанные claude с прошлой проверки, и обновляет respond-progress.json."""
    data = read_output(job, job["read"])
    if data:
        job["heard"] = time.monotonic()
    end = data.rfind(b"\n") + 1
    job["read"] += end
    actions = []
    for event in parse_events(data[:end].decode(errors="replace")):
        if event.get("type") == "result":
            job["result"] = event
        if job.get("backend") == "codex":
            if event.get("type") == "thread.started":
                job["session"] = event.get("thread_id")
            if event.get("type") == "item.completed" and (event.get("item") or {}).get("type") == "agent_message":
                job["last_message"] = event["item"].get("text", "")
            if event.get("type") in ("turn.completed", "turn.failed"):
                failed = event["type"] == "turn.failed"
                job["result"] = {"is_error": failed, "result": (event.get("error") or {}).get("message", "") if failed else job.get("last_message", "")}
        actions += event_actions(event)
    if actions:
        job["steps"] += len(actions)
        job["recent"] = (job["recent"] + actions)[-RECENT:]
        rounds.write_json(job["inputs"] / PROGRESS, {"round": job["number"], "at": now_text(), "steps": job["steps"],
                                                     "recent": job["recent"], "last": job["recent"][-1]})


def rules_of(allowed):
    return RULE.findall(allowed or "")


def denied_rules(tool, command, allowed):
    """Правило, которое разрешит отказанное: у Bash — по первому слову каждого сегмента команды, без `cd` и уже разрешённого."""
    if tool != "Bash":
        return [tool]
    words = []
    for segment in SEGMENTS.split(command):
        tokens = segment.split()
        while tokens and ASSIGNMENT.match(tokens[0]):
            tokens.pop(0)
        if tokens and tokens[0] != "cd":
            words.append(tokens[0])
    present = set(rules_of(allowed))
    return [f"Bash({word} *)" for word in dict.fromkeys(words) if not {f"Bash({word} *)", f"Bash({word}:*)"} & present]


def read_denied(inputs):
    return rounds.read_complete_json(inputs / DENIED) or []


def record_denials(inputs, number, result, allowed):
    """Ответчику некому подтвердить команду вне allowed_tools, и claude молча её отклоняет: отказ пишется, чтобы владелец разрешил его со страницы."""
    present = set(rules_of(allowed))
    entries = [entry for entry in read_denied(inputs) if entry["rule"] not in present]
    for denial in (result or {}).get("permission_denials") or []:
        tool, data = denial.get("tool_name", ""), denial.get("tool_input") or {}
        command = str(data.get("command", "")) if tool == "Bash" else json.dumps(data, ensure_ascii=False)
        known = {entry["rule"] for entry in entries}
        entries += [{"rule": rule, "tool": tool, "command": command, "round": number, "at": now_text()}
                    for rule in denied_rules(tool, command, allowed) if rule not in known]
    if entries or (inputs / DENIED).exists():
        rounds.write_json(inputs / DENIED, entries)


def allow_rule(inputs, registry, rule):
    """Разрешает со страницы только правило из отказов этого пакета: произвольное правило так в allowed_tools не попадёт."""
    entries = read_denied(inputs)
    if not rule or rule not in {entry["rule"] for entry in entries}:
        return False
    path = options_path(registry)
    saved = rounds.read_complete_json(path) or {}
    allowed = saved.get("allowed_tools") or ""
    if rule not in rules_of(allowed):
        rounds.write_json(path, {**saved, "allowed_tools": f"{allowed} {rule}".strip()})
    rounds.write_json(inputs / DENIED, [entry for entry in entries if entry["rule"] != rule])
    return True


def drop_progress(inputs):
    (inputs / PROGRESS).unlink(missing_ok=True)


def failed_round(inputs):
    return (rounds.read_complete_json(inputs / serve.RESPOND_FAILURE) or {}).get("round")


def options_path(registry):
    return Path(registry).parent / OPTIONS_FILE


def add_options(parser):
    saved = f"; запоминается в {OPTIONS_FILE} рядом со списком проверок"
    parser.add_argument("--backend", choices=("claude", "codex"), help=f"клиент фонового ответчика, по умолчанию claude{saved}")
    parser.add_argument("--permission-mode", help=f"режим прав claude ответчика, по умолчанию {DEFAULTS['permission_mode']}: без человека у терминала — с разрешёнными правками{saved}")
    parser.add_argument("--allowed-tools", help=f"значение --allowedTools для claude ответчика, например \"Bash(sayso *) Bash(git *)\"{saved}")
    parser.add_argument("--plugin-dir", help=f"каталог плагина sayso, если он не установлен у пользователя{saved}")
    parser.add_argument("--timeout", type=int, help=f"предел на один раунд ответчика, секунд, по умолчанию {DEFAULTS['timeout']}{saved}")
    parser.add_argument("--implement-timeout", type=int,
                        help=f"предел на раунд implement, секунд, по умолчанию {DEFAULTS['implement_timeout']}{saved}")


def resolve_options(args, registry):
    """Флаги перекрывают сохранённое в respond.json рядом с реестром и сохраняются туда: следующий запуск без флагов работает так же."""
    path = options_path(registry)
    saved = rounds.read_complete_json(path) or {}
    values = {key: saved.get(key, default) if getattr(args, key, None) is None else getattr(args, key) for key, default in DEFAULTS.items()}
    rounds.write_json(path, values)
    return argparse.Namespace(**values, file=path)


def current_options(options):
    """Правило, разрешённое со страницы, и пределы времени действуют со следующего раунда без перезапуска: они перечитываются из respond.json."""
    saved = rounds.read_complete_json(options.file) or {}
    return argparse.Namespace(**{**vars(options), **{key: saved.get(key, getattr(options, key)) for key in RELOADED}})


def round_timeout(inputs, number, options):
    """Раунд implement пишет тесты и код и гоняет сборку: общий предел обрывал его посреди работы."""
    request = rounds.read_complete_json(rounds.rounds_dir(inputs) / f"{number}-request.json") or {}
    return options.implement_timeout if request.get("kind") == rounds.IMPLEMENT else options.timeout


def registry_packs(registry):
    return {name: Path(pack["inputs"]) for name, pack in serve.load_registry(registry).items()}


def next_round(inputs, options):
    """Первый раунд без ответа, без живого захвата и не тот, на котором ответчик упал; пакет с `respond: false`
    и пакет, который ждёт сессия агента (`sayso rounds pending --wait`), пропускаются."""
    if not inputs.is_dir() or not enabled(inputs) or rounds.listener(inputs):
        return None

    def ttl(number):
        return max(rounds.CLAIM_TTL_SECONDS, round_timeout(inputs, number, options) + CLAIM_SHUTDOWN_GRACE)

    return rounds.take_round(inputs, RESPONDER, skip=failed_round(inputs), ttl=ttl, pid=os.getpid())


def start(name, inputs, taken, options, popen):
    number = taken["round"]
    job = {"name": name, "inputs": inputs, "number": number, "claim": taken["claim"], "process": None, "error": None}
    print(f"{name}: раунд {number}: отвечаю…", flush=True)
    backend = getattr(options, "backend", "claude")
    session = read_settings(inputs).get("codex_session" if backend == "codex" else "session")
    job.update(backend=backend, fresh=not session, session=session or (str(uuid.uuid4()) if backend == "claude" else None),
               started=time.monotonic(), read=0, steps=0, recent=[], result=None)
    drop_progress(inputs)
    job["timeout"] = round_timeout(inputs, number, options)
    try:
        repo = repo_of(inputs)
        command = (codex_command(inputs, number, job["session"], repo) if backend == "codex"
                   else claude_command(inputs, number, options, job["session"], job["fresh"], repo))
        write_log(inputs, number, f"{'новая сессия' if job['fresh'] else 'продолжаю сессию'} {job['session']}")
        job["output"] = tempfile.TemporaryFile("w+")
        job["process"] = popen(command, cwd=repo, stdin=subprocess.DEVNULL, stdout=job["output"], stderr=subprocess.STDOUT, text=True,
                                start_new_session=True)
    except ValueError as error:
        fail(job, str(error))
    except OSError as error:
        job["output"].close()
        fail(job, f"не запустился {backend}: {error}")
    return job


def fail(job, error):
    inputs, number = job["inputs"], job["number"]
    job["error"] = error
    if rounds.release_round(inputs, number, expected=job["claim"]):
        rounds.write_json(inputs / serve.RESPOND_FAILURE, {"round": number, "at": now_text(), "error": error})
    write_log(inputs, number, f"ошибка — {error}")
    print(f"{job['name']}: раунд {number}: ошибка — {error}", flush=True)


def lingering(job):
    """Ход закончен, а claude не вышел: ответ записан и итог хода пришёл LINGER секунд назад или claude молчит SILENCE секунд."""
    if not response_path(job["inputs"], job["number"]).exists():
        return False
    now = time.monotonic()
    if job["result"]:
        job.setdefault("ended", now)
    return now - job.get("ended", now) >= LINGER or now - job.get("heard", job["started"]) >= SILENCE


def finished(job, options):
    """Проверяет идущий раунд, не дожидаясь его: True, когда claude завершился или вышло время, и итог уже записан."""
    process, inputs, number = job["process"], job["inputs"], job["number"]
    backend = job.get("backend", "claude")
    code = process.poll()
    follow(job)
    stuck = code is None and lingering(job)
    if code is None and not stuck and time.monotonic() - job["started"] < job["timeout"]:
        return False
    error = None
    if code is None:
        kill_group(process)
        # ответ уже записан, claude оборвали на завершающих шагах: раунд отвечен, а не упал
        if response_path(inputs, number).exists():
            write_log(inputs, number, f"остановлен: ответ записан, а {backend} не завершился" if stuck
                      else f"остановлен по пределу {job['timeout']} с, ответ уже записан")
        else:
            error = f"нет ответа за {job['timeout']} с"
    else:
        text = read_output(job).decode(errors="replace")
        result = (job["result"] or {}).get("result")
        write_log(inputs, number, f"код {code}\n{result if isinstance(result, str) else text}")
        if code != 0:
            tail = text.strip().splitlines()[-1:] or [""]
            detail = result if (job["result"] or {}).get("is_error") and isinstance(result, str) else tail[0]
            error = f"{backend} завершился с кодом {code}: {detail}"
    job["output"].close()
    drop_progress(inputs)
    if backend == "claude":
        record_denials(inputs, number, job["result"], current_options(options).allowed_tools)
    if job["session"] and (code is None or code == 0 or response_path(inputs, number).exists()):
        save_session(inputs, job["session"], backend)
    if error is None and not response_path(inputs, number).exists():
        error = f"ход завершён без rounds/{number}-response.json"
    if error:
        fail(job, error)
    else:
        print(f"{job['name']}: раунд {number}: ответ готов за {time.monotonic() - job['started']:.0f}с", flush=True)
    return True


def step(packs, options, state, popen=subprocess.Popen):
    """Один оборот ответчика, не ждёт claude: проверяет идущий раунд, а если claude свободен — берёт следующий.
    Пакеты по кругу начиная со следующего за последним обслуженным: каждый получает раунд по очереди,
    и на всю машину одновременно идёт один claude. Возвращает идущий или только что взятый раунд."""
    job = state.get("job")
    if job:
        if not finished(job, options):
            return job
        state["job"] = None
    names = list(packs)
    if state.get("last") in names:
        after = names.index(state["last"]) + 1
        names = names[after:] + names[:after]
    current = current_options(options)
    for name in names:
        taken = next_round(packs[name], current)
        if taken is None:
            continue
        state["last"] = name
        job = start(name, packs[name], taken, current, popen)
        state["job"] = job if job["process"] else None
        return job
    return None


def kill_group(process):
    """claude запущен в своей группе: вместе с ним гасим и запущенные им тесты и сборки, иначе они остаются сиротами."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            break
        try:
            process.wait(timeout=2)
            break
        except subprocess.TimeoutExpired:
            continue
    process.wait()


def stop(state):
    job = state.pop("job", None)
    if job:
        kill_group(job["process"])
        job["output"].close()
        drop_progress(job["inputs"])
        released = rounds.release_round(job["inputs"], job["number"], expected=job["claim"])
        write_log(job["inputs"], job["number"], "ответчик остановлен, захват снят" if released else "ответчик остановлен")


def release_own_claims(packs):
    """При запуске снимаются захваты завершившихся ответчиков и старые захваты без PID."""
    for inputs in packs.values():
        for item in rounds.open_rounds(inputs):
            claim = item["claim"] or {}
            if claim.get("by") == RESPONDER and (not claim.get("pid") or not rounds.pid_alive(claim["pid"])):
                rounds.release_round(inputs, item["round"], expected=claim)


def lock_path(registry):
    return Path(registry).parent / LOCK


def lock_holder(registry):
    try:
        holder = int(lock_path(registry).read_text().strip() or 0)
    except (FileNotFoundError, ValueError):
        return None
    return holder if holder and rounds.pid_alive(holder) else None


def take_lock(registry):
    path = lock_path(registry)
    holder = lock_holder(registry)
    if holder and holder != os.getpid():
        return holder
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(os.getpid()))
    return None


def drop_lock(registry):
    path = lock_path(registry)
    if path.exists() and path.read_text().strip() == str(os.getpid()):
        path.unlink()


def busy_message(registry, holder):
    return f"Ответчик уже работает (pid {holder}, {lock_path(registry)}): sayso respond --watch и serve --respond — только один на машину"


def watch(packs, options, state, popen=subprocess.Popen):
    while True:
        try:
            step(packs(), options, state, popen)
        except (OSError, ValueError, yaml.YAMLError) as error:
            print(f"Ответчик: {error}", flush=True)
        time.sleep(serve.WATCH_SECONDS)


def respond_once(packs, options, state, popen=subprocess.Popen):
    job = step(packs, options, state, popen)
    while job and job["process"] and not finished(job, options):
        time.sleep(1)
    state.pop("job", None)
    return job


def main(argv=None, prog=None, popen=subprocess.Popen):
    parser = argparse.ArgumentParser(prog=prog, description="Фоновый ответчик: на каждый раунд без ответа продолжает сессию Claude Code или Codex пакета")
    parser.add_argument("--inputs", help="каталог одного пакета с rounds/; без него — все пакеты из списка проверок sayso serve")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--watch", action="store_true", help="каждые 5 с проверять пакеты и брать по раунду без ответа, по одному на машину")
    mode.add_argument("--once", action="store_true", help="ответить на один раунд и выйти (по умолчанию); код 1, если ответчик упал")
    add_options(parser)
    parser.add_argument("--registry", default=str(serve.DEFAULT_REGISTRY), help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.inputs:
        inputs = Path(args.inputs).resolve()
        if not inputs.is_dir():
            print(f"Нет каталога пакета {inputs}")
            return 1
        packs = lambda: {inputs.name: inputs}
    else:
        packs = lambda: registry_packs(args.registry)
    holder = take_lock(args.registry)
    if holder:
        print(busy_message(args.registry, holder))
        return 1
    state = {}
    try:
        options = resolve_options(args, args.registry)
        release_own_claims(packs())
        if args.watch:
            print(f"Ответчик следит за {args.inputs or 'всеми пакетами из ' + args.registry}", flush=True)
            watch(packs, options, state, popen)
        job = respond_once(packs(), options, state, popen)
        if job is None:
            print("Раундов без ответа и без захвата нет; раунд, на котором ответчик упал, пропускается, пока не удалишь "
                  f"{serve.RESPOND_FAILURE} в каталоге пакета")
        return 1 if job and job["error"] else 0
    except KeyboardInterrupt:
        return 0
    finally:
        stop(state)
        drop_lock(args.registry)


if __name__ == "__main__":
    sys.exit(main())
