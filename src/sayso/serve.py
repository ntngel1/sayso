import argparse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import itertools
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
import urllib.request

import yaml

from sayso import approvals, freshness, rebuild, respond, rounds

MARKER_HEADER = "X-Review-Pack"
MAX_BODY = 2 * 1024 * 1024
DEFAULT_REGISTRY = Path(os.environ.get("REVIEW_PACK_HOME", Path.home() / ".review-pack")) / "packs.json"
PACKS_PAGE = Path(__file__).parent / "templates" / "packs_template.html"
WATCH_SECONDS = 5
RESPOND_FAILURE = "respond-failure.json"


def load_registry(registry):
    return rounds.read_complete_json(Path(registry)) or {}


def register(registry, inputs, port=None):
    packs = load_registry(registry)
    inputs = str(Path(inputs).resolve())
    name = next((key for key, pack in packs.items() if pack["inputs"] == inputs), None)
    if name is None:
        base = Path(inputs).name
        name, suffix = base, 2
        while name in packs:
            name, suffix = f"{base}-{suffix}", suffix + 1
        packs[name] = {"inputs": inputs, "registered": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        if port:
            packs[name]["port"] = port
        rounds.write_json(Path(registry), packs)
    elif port and packs[name].get("port") != port:
        packs[name]["port"] = port
        rounds.write_json(Path(registry), packs)
    return name


def forget(registry, inputs):
    packs = load_registry(registry)
    inputs = str(Path(inputs).resolve())
    name = next((key for key, pack in packs.items() if pack["inputs"] == inputs), None)
    if name is not None:
        del packs[name]
        rounds.write_json(Path(registry), packs)
    return name


def pack_summary(name, inputs, responding=False):
    inputs = Path(inputs)
    meta = rounds.read_complete_json(inputs / "pack.json") or {}
    verdicts = rounds.read_complete_json(inputs / "verdicts.json") or {}
    history = rounds.load_rounds(inputs)
    latest_round_of = {}
    for item in history:
        for asked in item["request"].get("items", []):
            latest_round_of[asked["id"]] = item
    packed = approvals.packed_items(inputs)
    answers = 0
    for item_id, item in latest_round_of.items():
        answered = item["response"] and any(answer.get("id") == item_id for answer in item["response"].get("items", []))
        verdict = verdicts.get(item_id, {})
        replied = (verdict.get("reply") or {}).get("round") == item["round"] and not draft_item(meta, packed.get(item_id))
        if answered and not (replied or chosen_after(verdict, item["round"])):
            answers += 1
    draft = sum(1 for item_id, verdict in verdicts.items()
                if (verdict.get("v") in ("bad", "ask") and not verdict.get("sent")
                    and (item_id not in latest_round_of or chosen_after(verdict, latest_round_of[item_id]["round"])))
                or ((verdict.get("reply") or {}).get("v") == "reject" and not verdict["reply"].get("sent")))
    in_progress = next((item for item in history if item["response"] is None), None)
    sent_at = [rounds.read_complete_json(path) for path in rounds.rounds_dir(inputs).glob("*-request.json")]
    answered_at = [path.stat().st_mtime for path in rounds.rounds_dir(inputs).glob("*-response.json")]
    return {
        "name": name, "title": meta.get("title", name), "subtitle": meta.get("subtitle", ""), "branch": meta.get("branch", ""),
        "total": meta.get("total", 0), "done": sum(1 for verdict in verdicts.values() if verdict.get("v")),
        "answers": answers, "draft": draft,
        "round": {"number": in_progress["round"], "claimed": bool(in_progress["claim"]),
                  "created": in_progress["request"].get("created")} if in_progress else None,
        "answered": max(answered_at) if answered_at else None,
        "sent": max((request.get("created", "") for request in sent_at if request), default=None),
        "available": (inputs / "page.html").exists(),
        "respond": responder_summary(inputs, responding),
    }


def responder_claim(inputs):
    return next(({"round": item["round"], "kind": item["request"].get("kind") or "batch", "since": item["claim"].get("claimed_at")}
                 for item in rounds.open_rounds(inputs) if rounds.claim_live(item["claim"])
                 and item["claim"].get("by") == respond.RESPONDER), None)


def session_claim(inputs, now=None):
    """Раунд, который взяла сессия агента (`sayso rounds pending`), а не ответчик; истёкший захват не в счёт."""
    now = time.time() if now is None else now
    return next(({"round": item["round"], "kind": item["request"].get("kind") or "batch", "since": item["claim"].get("claimed_at"),
                  "by": item["claim"].get("by")}
                 for item in rounds.open_rounds(inputs) if rounds.claim_live(item["claim"], now)
                 and item["claim"].get("by") != respond.RESPONDER), None)


def busy_elsewhere(packs, own):
    """Ответчик на машине один: раунд этого пакета ждёт, пока он разбирает раунд другого."""
    own = Path(own).resolve()
    for name, pack in packs.items():
        inputs = Path(pack["inputs"])
        claim = responder_claim(inputs) if inputs.is_dir() and inputs.resolve() != own else None
        if claim:
            return {"pack": name, **claim}
    return None


def responder_summary(inputs, responding, packs=None):
    inputs = Path(inputs)
    settings = respond.read_settings(inputs) if inputs.is_dir() else {}
    failure = rounds.read_complete_json(inputs / RESPOND_FAILURE)
    claim = responder_claim(inputs)
    session_key = "codex_session" if settings.get("respond_backend") == "codex" else "session"
    return {"running": responding, "off": settings.get("respond") is False,
            "session": (settings.get(session_key) or "")[:8],
            "failed": {"round": failure.get("round"), "error": failure.get("error")} if failure else None,
            "claim": claim, "progress": claim_progress(inputs, claim), "last": last_log_line(inputs),
            "elsewhere": busy_elsewhere(packs, inputs) if responding and packs and not claim else None,
            "denied": [{key: entry.get(key) for key in ("rule", "command", "round")} for entry in respond.read_denied(inputs)],
            "listener": rounds.listener(inputs), "taken": session_claim(inputs), "inputs": str(inputs)}


def claim_progress(inputs, claim):
    """Что ответчик делает в захваченном раунде; файл от прежнего, брошенного раунда не показывается."""
    progress = rounds.read_complete_json(inputs / respond.PROGRESS) or {}
    if not claim or progress.get("round") != claim["round"]:
        return None
    return {key: progress.get(key) for key in ("steps", "last", "recent")}


def last_log_line(inputs, limit=120):
    """Последняя непустая строка respond.log без метки времени; журнал растёт без конца, поэтому читается только хвост."""
    try:
        with (inputs / respond.LOG).open("rb") as log:
            log.seek(max(0, log.seek(0, os.SEEK_END) - 4096))
            tail = log.read().decode(errors="replace")
    except FileNotFoundError:
        return None
    line = next((line.strip() for line in reversed(tail.splitlines()) if line.strip()), "")
    line = re.sub(r"^\[[^\]]*\] ", "", line)
    return (line if len(line) <= limit else line[:limit - 1] + "…") or None


def chosen_after(verdict, round_number):
    return ((verdict.get("history") or [{}])[-1].get("round") or 0) >= round_number


def draft_item(meta, item):
    """Ответ сценарию или допущению черновика не принимают: его закрывает только новая оценка, старый `reply` не в счёт."""
    return item is not None and "decision" not in item and (item.get("mode") or ("draft" if meta.get("draft") else "")) == "draft"


def kept_choice(item, verdict):
    """Выбор развилки совпадает с реализованным, а без него — с рекомендованным; у остальных пунктов выбора нет."""
    if "options" not in item:
        return True
    try:
        signed = approvals.chosen_signature("decision", item, verdict, approvals.alternatives) or {}
    except ValueError:
        return False
    return signed.get("chosen") == (item.get("implemented") or item.get("recommendation"))


def with_rewrite(item, packed):
    rewrites = approvals.choice_rewrites(packed.get(item.get("id")) or {}, item.get("choice"))
    return {**item, "rewrites": rewrites} if rewrites else item


def with_rewrites(inputs, body):
    """Выбор варианта развилки несёт `rewrites` — сценарии, которые агент перепишет под него, даже подтверждённые в этой пачке."""
    packed = approvals.packed_items(inputs)
    verdicts = rounds.read_complete_json(Path(inputs) / "verdicts.json") or {}
    expanded = {}
    for key in ("items", "confirmed"):
        items = body.get(key, [])
        if not isinstance(items, list):
            raise ValueError(f"{key}: ожидается список пунктов")
        expanded[key] = []
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"].strip():
                raise ValueError(f"{key}: у пункта должен быть id")
            saved = verdicts.get(item["id"]) or {}
            if item.get("choice") == "verify" or isinstance(saved, dict) and saved.get("choice") == "verify":
                raise ValueError(f"{item['id']}: запрос проверки нельзя отправить в пачке")
            expanded[key].append(with_rewrite(item, packed))
    return {**body, **expanded}


def only_confirmations(inputs, body):
    """Пачка без замечаний: каждое подтверждение — «верно» без заметки, без выбора не того, что сделано или рекомендовано,
    и без сценариев, которые этот выбор переписывает. Такую пачку агенту разбирать нечего. Заметка принятого риска —
    его причина для approvals.yaml, а не поручение агенту."""
    confirmed = body.get("confirmed") or []
    if body.get("items") or not confirmed:
        return False
    verdicts = rounds.read_complete_json(Path(inputs) / "verdicts.json") or {}
    packed = approvals.packed_items(inputs)
    for entry in confirmed:
        verdict = {"v": "ok", **verdicts.get(entry.get("id"), {}), **({"choice": entry["choice"]} if entry.get("choice") else {})}
        noted = (verdict.get("note") or "").strip() and verdict.get("choice") != approvals.RISK_CHOICE
        if verdict["v"] != "ok" or noted or verdict.get("choice") in ("own", "verify") or entry.get("rewrites"):
            return False
        if not kept_choice(packed.get(entry.get("id"), {}), verdict):
            return False
    return True


def chain_implement(name, inputs):
    chained = rounds.chain_implement(Path(inputs))
    if not chained:
        return None
    print(f"{name}: раунд {chained[1]}, работа по подписанному после раунда {chained[0]}", flush=True)
    return chained[1]


def chain_all(registry):
    for name, pack in load_registry(registry).items():
        try:
            chain_implement(name, pack["inputs"])
        except (OSError, ValueError) as error:
            print(f"{name}: работа по подписанному не заведена: {error}", flush=True)


def make_handler(registry, port, extra_hosts=()):
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}", *extra_hosts}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def send_body(self, status, body, content_type):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def send_data(self, path):
            """Данные страницы: ETag по времени и размеру файла — проверка свежести с телефона не тянет мегабайты заново."""
            if not path.exists():
                self.send_json(404, {"error": "нет data.json: пересобери страницу"})
                return
            stat = path.stat()
            tag = f'"{stat.st_mtime_ns:x}-{stat.st_size:x}"'
            if self.headers.get("If-None-Match") == tag:
                self.send_response(304)
                self.send_header("ETag", tag)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("ETag", tag)
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def send_json(self, status, data):
            self.send_body(status, json.dumps(data, ensure_ascii=False).encode(), "application/json; charset=utf-8")

        def redirect(self, location):
            self.send_response(302)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def trusted(self):
            # Чужой сайт в том же браузере может слать запросы на localhost: без своего заголовка и
            # нашего Host запрос отклоняем, иначе он подложит агенту пачку с чужими «замечаниями».
            if self.headers.get("Host") not in allowed_hosts:
                self.send_json(403, {"error": "неизвестный Host"})
                return False
            if "/api/" in self.path and self.headers.get(MARKER_HEADER) != "1":
                self.send_json(403, {"error": f"нет заголовка {MARKER_HEADER}"})
                return False
            return True

        def read_body(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                raise ValueError("слишком большое тело запроса")
            return json.loads(self.rfile.read(length) or b"null")

        def route(self):
            path = self.path.split("?", 1)[0]
            if not path.startswith("/p/"):
                return None, None, path
            name, slash, rest = path[3:].partition("/")
            pack = load_registry(registry).get(name)
            return name, Path(pack["inputs"]) if pack else None, slash + rest

        def do_GET(self):
            if not self.trusted():
                return
            name, inputs, rest = self.route()
            if name is None:
                if rest == "/api/packs":
                    packs = load_registry(registry)
                    responding = bool(respond.lock_holder(registry))
                    self.send_json(200, [pack_summary(key, pack["inputs"], responding) for key, pack in packs.items()])
                elif rest in ("/", "/index.html"):
                    self.send_body(200, PACKS_PAGE.read_bytes(), "text/html; charset=utf-8")
                else:
                    self.send_json(404, {"error": "не найдено"})
                return
            if inputs is None:
                self.send_json(404, {"error": f"проверки {name} нет в списке"})
            elif rest == "":
                self.redirect(f"/p/{name}/")
            elif rest in ("/", "/index.html"):
                self.send_body(200, (inputs / "page.html").read_bytes(), "text/html; charset=utf-8")
            elif rest == "/data.json":
                self.send_data(inputs / "data.json")
            elif rest == "/api/state":
                path = inputs / "verdicts.json"
                try:
                    verdicts = json.loads(path.read_text()) if path.exists() else {}
                    if not isinstance(verdicts, dict):
                        raise ValueError("ожидается объект")
                except (OSError, ValueError) as error:
                    self.send_json(500, {"error": f"не удалось прочитать оценки: {error}"})
                    return
                responding = bool(respond.lock_holder(registry))
                self.send_json(200, {"reviewPack": True, "pack": name, "verdicts": verdicts, "rounds": rounds.load_rounds(inputs),
                                     "build": build_status(inputs), "respond": responder_summary(inputs, responding, load_registry(registry))})
            else:
                self.send_json(404, {"error": "не найдено"})

        def do_PUT(self):
            self.save_ratings(partial=False)

        def do_PATCH(self):
            self.save_ratings(partial=True)

        def save_ratings(self, partial):
            if not self.trusted():
                return
            name, inputs, rest = self.route()
            if inputs is None or rest != "/api/verdicts":
                self.send_json(404, {"error": "не найдено"})
                return
            try:
                verdicts = self.read_body()
            except ValueError as error:
                self.send_json(400, {"error": str(error)})
                return
            if not isinstance(verdicts, dict):
                self.send_json(400, {"error": "ожидается объект"})
                return
            path = inputs / "verdicts.json"
            try:
                with rounds.round_lock(inputs, ".ratings.lock"):
                    previous = json.loads(path.read_text()) if path.exists() else {}
                    if not isinstance(previous, dict):
                        raise ValueError("ожидается объект оценок")
                    if partial:
                        changes = verdicts
                        if any(not isinstance(edit, dict) or set(edit) not in ({"before", "after"}, {"before", "after", "submission"})
                               or ("submission" in edit and not isinstance(edit["submission"], str))
                               or any(edit[k] is not None and not isinstance(edit[k], dict) for k in ("before", "after"))
                               for edit in changes.values()):
                            self.send_json(400, {"error": "ожидаются изменения оценок с before и after"})
                            return
                        conflicts = [key for key, edit in changes.items() if previous.get(key) != edit["before"]]
                        if conflicts:
                            self.send_json(409, {"error": "оценки уже изменились: " + ", ".join(conflicts),
                                                 "current": {key: previous.get(key) for key in conflicts}})
                            return
                        verdicts = dict(previous)
                        for key, edit in changes.items():
                            if edit["after"] is None:
                                verdicts.pop(key, None)
                            else:
                                verdicts[key] = edit["after"]
                    head = (rounds.read_complete_json(inputs / "pack.json") or {}).get("head", "")
                    stamped = approvals.stamp(previous, verdicts, approvals.packed_items(inputs), head)
                    submissions = {key: f"{edit['submission']}:{key}" for key, edit in changes.items() if edit.get("submission")} if partial else {}
                    questions = approvals.send_questions(inputs, stamped, head, submissions)
                    rounds.write_json(path, stamped)
            except (OSError, ValueError) as error:
                self.send_json(500, {"error": f"не удалось сохранить оценки: {error}"})
                return
            for item_id, number in questions.items():
                print(f"{name}: вопрос {item_id}, раунд {number}", flush=True)
            self.send_json(200, {"ok": True, "questions": questions, **({"saved": {key: stamped.get(key) for key in changes}} if partial else {})})

        def allow_rule(self, name, inputs):
            try:
                rule = str((self.read_body() or {}).get("rule") or "")
            except (ValueError, AttributeError) as error:
                self.send_json(400, {"error": str(error)})
                return
            if not respond.allow_rule(inputs, registry, rule):
                self.send_json(400, {"error": f"правила {rule} нет среди отказов ответчика в этом пакете"})
                return
            print(f"{name}: ответчику разрешено {rule}, действует со следующего раунда", flush=True)
            self.send_json(200, responder_summary(inputs, bool(respond.lock_holder(registry)), load_registry(registry)))

        def do_POST(self):
            if not self.trusted():
                return
            name, inputs, rest = self.route()
            if inputs is not None and rest == "/api/respond/retry":
                (inputs / RESPOND_FAILURE).unlink(missing_ok=True)
                print(f"{name}: ответчик возьмёт упавший раунд снова", flush=True)
                self.send_json(200, {"ok": True})
                return
            if inputs is not None and rest == "/api/respond/allow":
                self.allow_rule(name, inputs)
                return
            if inputs is None or rest != "/api/rounds":
                self.send_json(404, {"error": "не найдено"})
                return
            try:
                body = self.read_body()
                if not isinstance(body, dict):
                    raise ValueError("ожидается объект с параметрами раунда")
            except ValueError as error:
                self.send_json(400, {"error": str(error)})
                return
            if (body.get("kind") == rounds.IMPLEMENT or body.get("then_implement")) and not (inputs / approvals.TASK_FILE).exists():
                self.send_json(400, {"error": "запуск работы — только для пакета задачи"})
                return
            if body.get("kind") == rounds.IMPLEMENT:
                self.start_implement(name, inputs, body)
                return
            then = {"note": str(body.get("note") or "").strip()} if body.get("then_implement") else None
            try:
                body = with_rewrites(inputs, body)
                number = rounds.create_round(inputs, body.get("items") or [], body.get("head", ""), body.get("confirmed") or [],
                                             then_implement=then)
            except ValueError as error:
                self.send_json(409, {"error": str(error)})
                return
            if only_confirmations(inputs, body):
                rounds.write_json(rounds.rounds_dir(inputs) / f"{number}-response.json",
                                  {"round": number, "status": "fixed", "note": "только подтверждения", "items": []})
                print(f"{name}: пачка {number}, только подтверждения ({len(body['confirmed'])}), закрыта без агента", flush=True)
                implement = chain_implement(name, inputs) if then else None
                self.send_json(200, {"round": number, **({"implement": implement} if implement else {})})
                return
            print(f"{name}: пачка {number}, замечаний {len(body.get('items') or [])}, подтверждено {len(body.get('confirmed') or [])}", flush=True)
            self.send_json(200, {"round": number})

        def start_implement(self, name, inputs, body):
            try:
                number = rounds.create_round(inputs, [], body.get("head", ""), kind=rounds.IMPLEMENT, note=str(body.get("note") or "").strip())
            except ValueError as error:
                self.send_json(409, {"error": str(error)})
                return
            print(f"{name}: раунд {number}, работа по подписанному", flush=True)
            self.send_json(200, {"round": number})

    return Handler


def build_status(inputs):
    """Отстал ли пакет от головы worktree и чем кончилась последняя пересборка --watch."""
    saved_path = inputs / "pack.yaml"
    if not saved_path.exists():
        return None
    saved = yaml.safe_load(saved_path.read_text()) or {}
    repo = saved.get("repo")
    built = (rounds.read_complete_json(inputs / "pack.json") or {}).get("head", "")
    head = subprocess.run(["git", "-C", repo, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip() if repo else ""
    failure = rounds.read_complete_json(inputs / rebuild.REBUILD_FAILURE) or {}
    if built and head.startswith(built) and failure.get("head") != head:
        failure = {}
    changed = freshness.differences(inputs, saved) if (inputs / freshness.MANIFEST).exists() else {}
    return {"built": built, "head": head, "behind": bool(built and head and not head.startswith(built)), "error": failure.get("error"),
            "errors": failure.get("errors") or [], "draft": draft_status(inputs),
            **({"changed_inputs": list(changed)} if changed else {})}


def draft_status(inputs):
    checked = rounds.read_complete_json(inputs / rebuild.DRAFT_CHECK)
    if not isinstance(checked, dict):
        return None
    errors = checked.get("errors") or []
    return {"errors": errors, "total": len(errors), "warnings": checked.get("warnings") or 0}


def watched_state(saved, inputs):
    """Что пересобирает пакет: время изменения файлов спеки, журнала, результатов мутаций, ослаблений, вердиктов судьи и HEAD репозитория."""
    paths = [path for path in Path(saved["spec"]).glob("*") if path.is_file()]
    paths += [Path(saved[key]) for key in ("journal", "weakening", "judge") if saved.get(key)]
    for part in (Path(part) for part in (saved.get("mutations") or "").split(",") if part):
        paths += sorted(part.rglob("mutations.json")) if part.is_dir() else [part]
    head = subprocess.run(["git", "-C", saved["repo"], "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    manifest = freshness.capture(saved) if (inputs / freshness.MANIFEST).exists() else None
    return sorted((str(path), path.stat().st_mtime) for path in paths if path.exists()), head, manifest


def failure_lines(output, limit=8):
    """Строки последнего блока «Ошибки (N):» отчёта валидатора; без блока — хвост вывода."""
    lines = output.splitlines()
    starts = [index for index, line in enumerate(lines) if line.startswith("Ошибки (")]
    if not starts:
        return [line.strip() for line in lines if line.strip()][-3:]
    errors = [line.strip() for line in itertools.takewhile(lambda line: line.startswith("  "), lines[starts[-1] + 1:])]
    return errors if len(errors) <= limit else [*errors[:limit - 1], f"и ещё {len(errors) - limit + 1}"]


def claimed_round(inputs, now=None):
    """Раунд без ответа с живым захватом: ответчик коммитит промежуточную спеку, пересборка на ней падала бы зря."""
    now = time.time() if now is None else now
    return next((item["round"] for item in rounds.open_rounds(inputs) if rounds.claim_live(item["claim"], now)), None)


def watch_once(registry, seen, run=subprocess.run):
    """Один обход пакетов с pack.yaml: первый раз запоминает состояние, при изменении пересобирает. По одному, по очереди.
    Пока раунд пакета захвачен, пересборка откладывается, а состояние не запоминается: после раунда пакет пересоберётся."""
    for name, pack in load_registry(registry).items():
        saved_path = Path(pack["inputs"]) / "pack.yaml"
        if not saved_path.exists():
            continue
        saved = yaml.safe_load(saved_path.read_text()) or {}
        inputs = Path(pack["inputs"])
        state = watched_state(saved, inputs)
        if name in seen and seen[name] != state:
            working = claimed_round(pack["inputs"])
            if working is not None:
                if seen.get((name, "deferred")) != working:
                    print(f"{name}: пересборка отложена, ответчик разбирает раунд {working}", flush=True)
                    seen[(name, "deferred")] = working
                continue
            seen.pop((name, "deferred"), None)
            result = run([sys.executable, "-m", "sayso.cli", "rebuild", pack["inputs"]], capture_output=True, text=True)
            tail = (result.stderr or result.stdout or "").strip().splitlines()[-1:] or [""]
            print(f"{name}: пересборка {'готова' if result.returncode == 0 else 'упала: ' + tail[0]}", flush=True)
            failure = Path(pack["inputs"]) / rebuild.REBUILD_FAILURE
            if result.returncode == 0:
                failure.unlink(missing_ok=True)
            else:
                output = "\n".join(part for part in (result.stdout, result.stderr) if part)
                rounds.write_json(failure, {"head": state[1], "error": tail[0], "errors": failure_lines(output)})
            state = watched_state(rebuild.load(inputs), inputs)
        seen[name] = state


def watch_step(registry, seen, responder=None, run=subprocess.run, popen=subprocess.Popen, rebuilds=True):
    """Оборот сторожа: пересборки (с --watch), раунды implement после закрытых пачек с `then_implement`, затем шаг ответчика.
    Ответчик claude не ждёт, поэтому долгий раунд не задерживает пересборки."""
    if rebuilds:
        try:
            watch_once(registry, seen, run)
        except (OSError, ValueError, yaml.YAMLError, subprocess.CalledProcessError) as error:
            print(f"Наблюдение за пакетами: {error}", flush=True)
    try:
        chain_all(registry)
    except (OSError, ValueError) as error:
        print(f"Работа по подписанному: {error}", flush=True)
    if responder is None:
        return
    options, state = responder
    try:
        respond.step(respond.registry_packs(registry), options, state, popen)
    except (OSError, ValueError, yaml.YAMLError) as error:
        print(f"Ответчик: {error}", flush=True)


def watch(registry, responder=None, rebuilds=True):
    seen = {}
    while True:
        watch_step(registry, seen, responder, rebuilds=rebuilds)
        time.sleep(WATCH_SECONDS)


def server_alive(port):
    request = urllib.request.Request(f"http://127.0.0.1:{port}/api/packs", headers={MARKER_HEADER: "1"})
    try:
        with urllib.request.urlopen(request, timeout=1) as response:
            return isinstance(json.loads(response.read()), list)
    except (OSError, ValueError):
        return False


def extra_hosts(bind_host, allow_hosts, port):
    hosts = [host if ":" in host else f"{host}:{port}" for host in allow_hosts]
    if bind_host not in ("127.0.0.1", "0.0.0.0"):
        hosts.append(f"{bind_host}:{port}")
    return list(dict.fromkeys(hosts))


def main(argv=None, prog=None):
    parser = argparse.ArgumentParser(prog=prog, description="Общий локальный сервер проверок review-pack: оценки в файл и пачки замечаний агенту")
    parser.add_argument("--inputs", required=True, help="каталог пакета с page.html")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--host", default="127.0.0.1", help="адрес, на котором слушать; 0.0.0.0 — все интерфейсы")
    parser.add_argument("--allow-host", action="append", default=[], help="ещё один допустимый Host (host или host:port), например адрес Mac в сети телефона; можно несколько раз")
    parser.add_argument("--forget", action="store_true", help="убрать пакет из списка проверок")
    parser.add_argument("--watch", action="store_true", help="каждые 5 с пересобирать пакеты с pack.yaml, когда меняются спека, журнал, мутации, судья или HEAD")
    parser.add_argument("--respond", action="store_true", help="с --watch: ответчик в том же процессе разбирает раунды всех пакетов, по одному на машину (см. sayso respond)")
    respond.add_options(parser)
    parser.add_argument("--registry", default=str(DEFAULT_REGISTRY), help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.respond and not args.watch:
        print("--respond работает только вместе с --watch")
        return 1
    if args.forget:
        name = forget(args.registry, args.inputs)
        print(f"Проверка {name} убрана из списка" if name else "Такой проверки в списке нет")
        return 0
    if not (Path(args.inputs) / "page.html").exists():
        print(f"Нет {Path(args.inputs) / 'page.html'}: сначала собери страницу: sayso page")
        return 1
    if server_alive(args.port):
        name = register(args.registry, args.inputs, args.port)
        print(f"Сервер уже работает, проверка добавлена: http://127.0.0.1:{args.port}/p/{name}/")
        if args.watch:
            print("--watch и --respond действуют только в процессе, который запустил сервер")
        return 0
    if args.respond:
        holder = respond.take_lock(args.registry)
        if holder:
            print(respond.busy_message(args.registry, holder))
            return 1
    try:
        return run_server(args)
    finally:
        if args.respond:
            respond.drop_lock(args.registry)


def run_server(args):
    try:
        server = ThreadingHTTPServer((args.host, args.port), BaseHTTPRequestHandler)
        port = server.server_port
        hosts = extra_hosts(args.host, args.allow_host, port)
        server.RequestHandlerClass = make_handler(args.registry, port, hosts)
    except OSError as error:
        print(f"Порт {args.port} занят чем-то другим ({error}); укажи --port")
        return 1
    name = register(args.registry, args.inputs, port)
    print(f"Проверка: http://127.0.0.1:{port}/p/{name}/\nВсе проверки: http://127.0.0.1:{port}/", flush=True)
    for host in hosts:
        print(f"С другого устройства: http://{host}/p/{name}/", flush=True)
    state = {}
    responder = None
    if args.respond:
        responder = respond.resolve_options(args, args.registry), state
        respond.release_own_claims(respond.registry_packs(args.registry))
    threading.Thread(target=watch, args=(args.registry, responder, args.watch), daemon=True).start()
    if args.watch:
        print("Пакеты с pack.yaml пересобираются при изменении спеки, журнала, мутаций и HEAD", flush=True)
    if responder:
        print("Ответчик разбирает раунды всех пакетов, кроме тех, где в pack.yaml respond: false", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        respond.stop(state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
