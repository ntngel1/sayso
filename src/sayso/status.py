import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import time

import yaml

from sayso import approvals, chat, effective, files, freshness, gate, pin_pack, pins, rebuild, respond, rounds, serve, task_pack, test_coverage, validate, weakening

MAX_IDS = 8
HANDOFF = "handoff.json"


def ids_text(ids):
    more = f" и ещё {len(ids) - MAX_IDS}" if len(ids) > MAX_IDS else ""
    return ", ".join(ids[:MAX_IDS]) + more


def spec_facts(draft, signed, states, failed=()):
    scenarios, decisions = draft["scenario"], draft["decision"]
    return {
        "scenarios": {"total": len(scenarios),
                      "signed": sum(1 for item in scenarios if approvals.current_signature(signed, "scenario", item)),
                      "unsigned": len(gate.unsigned(draft, signed, states)),
                      "guard": sum(1 for item in scenarios if item.get("kind") == "guard")},
        "decisions": {"total": len(decisions),
                      "signed": sum(1 for item in decisions if approvals.current_signature(signed, "decision", item)),
                      "open": len(gate.forks(draft, signed))},
        "assumptions": {"total": len(draft["assumption"]), "high_unconfirmed": len(gate.assumptions_high(draft, signed, failed))},
    }


def open_forks(draft, signed):
    found = {item["id"] for item in gate.forks(draft, signed)}
    return [{"id": item["id"], "title": approvals.flat(item.get("title")), "raised": item.get("raised"),
             "blocking": bool(item.get("blocking")), "implemented": item.get("implemented")}
            for item in draft["decision"] if item.get("id") in found]


def verification_queue(draft, signed, verdicts):
    checks = []
    for item in draft["assumption"]:
        if approvals.retired_of(item):
            continue
        entry = approvals.current_signature(signed, "assumption", item)
        outcome = approvals.assumption_outcome(item, entry)
        verdict = verdicts.get(item["id"]) or {}
        requested = (isinstance(verdict, dict) and verdict.get("choice") == "verify" and verdict.get("v") == "ok"
                     and verdict.get("hash") == approvals.item_hash("assumption", item))
        if outcome != "contradicted" and not (requested and outcome == "unverified"):
            continue
        plan = item.get("verification_plan") or {}
        checks.append({"id": item["id"], "claim": item.get("assumption"), "system": item.get("system"),
                       "outcome": outcome, "verify_by": item.get("verify_by"),
                       **{key: plan[key] for key in ("environment", "expected", "owner", "blocked_by") if isinstance(plan, dict) and key in plan}})
    return checks


def pin_facts(draft, signed, states, pinned):
    """High-сценарии с действующей подписью «верно» — те же, чьи тесты считает долгом `gate`; `judged` — подписанные по судье."""
    high = [scenario["id"] for scenario in draft["scenario"]
            if scenario.get("risk") == "high" and scenario.get("kind") != "guard" and states.get(scenario["id"], ("",))[0] != "dropped"
            and not approvals.retired_of(scenario)
            and (approvals.current_signature(signed, "scenario", scenario) or {}).get("verdict") == "approved"]
    approved = [entry for entry in pinned if entry.get("verdict") == "approved"]
    current = {entry.get("scenario") for entry in approved if not entry.get("stale")}
    stale = [item for item in high if item not in current and any(entry.get("scenario") == item for entry in approved)]
    missing = [item for item in high if item not in current and item not in stale]
    judged = {entry.get("scenario") for entry in approved if entry.get("judge") and not entry.get("stale")}
    return {"signed": len(high) - len(stale) - len(missing), "stale": len(stale), "missing": len(missing),
            "judged": sum(1 for item in high if item in judged), "stale_ids": stale, "missing_ids": missing}


def last_answer(pack):
    """Последний раунд пакета, если на него уже есть ответ, и ошибки этого ответа; битый ответ — тоже ошибка."""
    history = sorted(rounds.load_rounds(pack), key=lambda item: item["round"])
    if not history or history[-1]["response"] is None:
        return None
    number = history[-1]["round"]
    try:
        return {"round": number, "problems": rounds.answer_problems(pack, number)}
    except (OSError, ValueError, KeyError, AttributeError) as error:
        return {"round": number, "problems": [f"ответ не читается: {error}"]}


def unclaimed(pack, now=None):
    now = time.time() if now is None else now
    return [item["round"] for item in rounds.open_rounds(pack) if not rounds.claim_live(item["claim"], now)]


def responder_on(pack):
    """Ответчик возьмёт раунды пакета: жив процесс из respond.lock рядом со списком проверок, пакет не выключен для него."""
    return bool(respond.lock_holder(serve.DEFAULT_REGISTRY)) and respond.enabled(pack)


def read_pack_object(path):
    found = rounds.read_complete_json(path)
    if found is None and not path.exists():
        return {}
    if not isinstance(found, dict):
        raise ValueError(f"{path}: ожидается объект JSON")
    return found


def pin_cards(pack):
    path = pack / "claims.json"
    items = read_pack_object(path).get("items", [])
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise ValueError(f"{path}: ожидается список объектов items")
    cards = [item for item in items if "pin" in item]
    unidentified = [{"scenario": item["scenario"], "test": pin_pack.test_key(test),
                     "reason": "incomplete" if test.get("found") else "missing"}
                    for item in cards for test in item["pin"].get("tests", []) if not test.get("found") or test.get("truncated")]
    return {"total": len(cards), "signed": sum(bool(item.get("readonly")) for item in cards),
            "queued": sum(item.get("section") == "tests" and not item.get("readonly") for item in cards),
            "unidentified_bodies": unidentified}


def pack_facts(pack, saved, abandoned=False):
    """У брошенного изменения «отстал» и устаревшие пункты не считаются: Stop-хук не должен требовать пересборки."""
    meta = read_pack_object(pack / "pack.json")
    head = meta.get("head") or ""
    if not isinstance(head, str):
        raise ValueError(f"{pack / 'pack.json'}: ожидается строка head")
    repo = saved.get("repo") or ""
    worktree_head = subprocess.run(["git", "-C", repo, "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    facts = {"path": str(pack), "repo": repo, "head": head, "worktree_head": worktree_head, "session": saved.get("session") or "",
             "codex_session": saved.get("codex_session") or "",
             "behind": not abandoned and bool(head) and not worktree_head.startswith(head),
             "changed_inputs": freshness.differences(pack, saved) if not abandoned else {},
             "built_inputs": rounds.read_complete_json(pack / freshness.MANIFEST), "pin_cards": pin_cards(pack),
             "stale_items": [item["id"] for item in validate.stale_items(repo, pack, head)] if head and not abandoned else [],
             "open_rounds": [item["round"] for item in rounds.open_rounds(pack)], "rounds": len(rounds.load_rounds(pack)),
             "unclaimed_rounds": unclaimed(pack), "listening": bool(rounds.listener(pack)), "responder": responder_on(pack),
             "unproven": rounds.unproven_tests(pack), "last_answer": last_answer(pack),
             "unread_answers": serve.pack_summary(pack.name, pack)["answers"], "chat": chat.facts(pack)}
    if saved.get("mutations"):
        facts["mutations"] = saved["mutations"]
    facts["validation"] = {}
    for name in ("draft-check.json", "page-check.json"):
        path = pack / name
        if not path.exists():
            continue
        record = rounds.read_complete_json(path)
        if not isinstance(record, dict) or not isinstance(record.get("errors"), list) or not isinstance(record.get("warnings"), (int, list)):
            raise ValueError(f"{path}: повреждён результат проверки, пересобери пакет")
        warnings = record["warnings"]
        facts["validation"][name] = {"head": record.get("head"), "errors": len(record["errors"]),
                                     "warnings": warnings if isinstance(warnings, int) else len(warnings), "path": str(path)}
    coverage_path = pack / test_coverage.REPORT
    changed = facts["changed_inputs"]
    coverage = rounds.read_complete_json(coverage_path) if test_coverage.REPORT not in changed.get("outputs", []) else None
    if isinstance(coverage, dict) and all(isinstance(coverage.get(key), dict) for key in ("counts", "repositories")):
        stale = facts["behind"] or any(key not in ("page", "outputs") for key in changed)
        facts["test_coverage"] = {"path": str(coverage_path), "state": "stale" if stale else "current",
                                  "counts": coverage["counts"], "repositories": coverage["repositories"],
                                  "journal_only": coverage.get("journal_only", []), "complete": coverage.get("complete", False)}
    else:
        facts["test_coverage"] = {"path": str(coverage_path), "state": "unavailable", "counts": {}, "repositories": {}, "complete": False}
    if saved.get("weakening") and Path(saved["weakening"]).exists():
        entries = weakening.load(saved["weakening"])
        facts["weakening"] = sum(map(weakening.is_open, entries))
        facts["weakening_explained"] = weakening.explained_count(entries)
    return facts


def outside_touches(change, saved, own):
    """Сбой подсчёта не роняет status: Stop-хук пропустил бы пакет целиком вместе с проверкой «отстал»."""
    if not saved.get("repo"):
        return {}
    if not change.get("base"):
        return {"outside_touches_error": "в change.yaml нет base"}
    try:
        return {"outside_touches": [item["name"] for item in files.touched(saved["repo"], change, change["base"], own=own) if not item["in_touches"]]}
    except (OSError, ValueError, yaml.YAMLError, subprocess.CalledProcessError) as error:
        return {"outside_touches_error": (getattr(error, "stderr", None) or str(error)).strip()}


def merged_facts(spec_dir):
    """Влитые задачи без capability в change.yaml читаются под запасным именем — владелец должен это знать."""
    spec_dir = Path(spec_dir).resolve()
    if spec_dir.parent.name != "changes":
        return {}
    found = effective.fallbacks(spec_dir.parent.parent, spec_dir.name)
    facts = {"merged_without_capability": [{"task": task, "capability": name} for task, name in found]} if found else {}
    return {**facts, **uncompressed(spec_dir)}


def uncompressed(spec_dir):
    """Подсказка об уборке, не долг: вне git или без основной ветки её просто нет."""
    try:
        found = [path.name for path, _ in effective.landed(spec_dir.parent.parent, spec_dir.name)]
    except (OSError, ValueError, subprocess.CalledProcessError):
        return {}
    return {"uncompressed": found} if found else {}


def is_ancestor(repo, commit, head):
    return subprocess.run(["git", "-C", repo, "merge-base", "--is-ancestor", commit, head], capture_output=True).returncode == 0


def base_facts(change, saved, abandoned):
    """Перенос — base не предок HEAD или лежит в основной ветке раньше точки ответвления. Просто «merge-base ≠ base» нельзя:
    у ветки-стека на чужой ветке base вне основной ветки. Сбой git не роняет status, как и у outside_touches."""
    repo, base = saved.get("repo"), change.get("base")
    if not repo or not base or abandoned:
        return {}
    try:
        main = files.main_branch(repo)
        if not main:
            return {}
        sha = subprocess.run(["git", "-C", repo, "rev-parse", "--verify", "-q", f"{base}^{{commit}}"], capture_output=True, text=True).stdout.strip()
        if not sha:
            raise ValueError(f"base {base} из change.yaml нет в репозитории")
        fork = files.git(repo, "merge-base", "HEAD", main).strip()
        moved = not is_ancestor(repo, sha, "HEAD") or (sha != fork and is_ancestor(repo, sha, main))
        ours, theirs = (set(files.git(repo, "diff", "--name-only", start, head).split()) for start, head in ((fork if moved else sha, "HEAD"), (fork, main)))
        return {"base": {"sha": str(base), "main": main, "main_ahead": int(files.git(repo, "rev-list", "--count", f"{fork}..{main}")),
                         "overlap": len(ours & theirs), "moved": moved}}
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        return {"base_error": (getattr(error, "stderr", None) or str(error)).strip()}


def phase(facts, signed, implementing):
    if facts.get("abandoned"):
        return "abandoned"
    blocking = any(fork["blocking"] for fork in facts["forks"])
    if not signed:
        return "intake"
    if blocking or facts["counts"]["scenarios"]["unsigned"]:
        return "approve"
    if facts["reworks"] or facts["tests_locked"] or not implementing:
        return "implement"
    if facts["pins"]["stale"] or facts["pins"]["missing"]:
        return "pin"
    return "ready" if facts["gate"]["verdict"] == "pass" and not pack_stale(facts.get("pack") or {}) else "verify"


def pack_stale(pack):
    return any(pack.get(key) for key in ("behind", "changed_inputs", "stale_items"))


def handoff_fingerprint(facts, pack):
    state = facts["pack"]
    spec = {key: facts.get(key) for key in ("task", "abandoned", "base", "base_error", "outside_touches", "outside_touches_error")}
    package = {key: state.get(key) for key in ("built_inputs", "head", "rounds", "open_rounds", "last_answer", "changed_inputs", "stale_items")}
    verdicts = freshness.digest(pack / "verdicts.json")
    files = {path.name: freshness.digest(path) for path in sorted(rounds.rounds_dir(pack).glob("*.json"))
             if rounds.REQUEST.fullmatch(path.name) or path.name.endswith("-response.json")}
    inputs = [spec, package, verdicts, files]
    checks = facts["gate"].get("verified") or facts["gate"].get("last_verified")
    if checks:
        inputs.append([{key: check.get(key) for key in ("id", "fingerprint", "ok", "stale")} for check in checks])
    return json_digest(inputs)


def json_digest(data):
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def handoff_summary(facts):
    return {key: value for key, value in facts.items() if key not in ("checks", "handoff")}


def handoff_state(pack, facts, existing):
    path = pack / HANDOFF
    metadata = existing.get("handoff") if isinstance(existing, dict) else None
    if not path.is_file():
        state, reason = "missing", "файл сводки отсутствует"
    elif not isinstance(existing, dict):
        state, reason = "stale", "не удалось прочитать сводку как объект JSON"
    elif not isinstance(metadata, dict) or not metadata.get("fingerprint"):
        state, reason = "stale", "в сводке нет проверяемого отпечатка пакета"
    elif metadata.get("summary") != json_digest(handoff_summary(existing)):
        state, reason = "stale", "содержимое сводки изменилось после записи"
    elif pack_stale(facts["pack"]) or metadata["fingerprint"] != handoff_fingerprint(facts, pack):
        state, reason = "stale", "после записи сводки пакет или его входы изменились"
    else:
        state, reason = "current", "сводка соответствует пакету"
    return {"path": str(path), "state": state, "reason": reason, **({"at": metadata["at"]} if isinstance(metadata, dict) and "at" in metadata else {})}


def write_handoff(pack, facts, existing):
    path = pack / HANDOFF
    if path.exists() and not isinstance(existing, dict):
        raise ValueError(f"{path}: повреждена сводка с возможными результатами ручных проверок")
    entry = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "fingerprint": handoff_fingerprint(facts, pack),
             "summary": json_digest(handoff_summary(facts))}
    facts["handoff"] = {**entry, "path": str(path), "state": "current"}
    rounds.write_json(path, {**facts, **({"checks": existing["checks"]} if existing and "checks" in existing else {})})


def chat_hint(pack):
    found = pack.get("chat") or {}
    asked = found.get("allowed") and (found.get("count") or found.get("tests"))
    return f" — спроси в чате: `sayso chat questions --pack {pack['path']}`" if asked else ""


def next_step(facts):
    pack, base = facts.get("pack") or {}, facts.get("base") or {}
    hint = chat_hint(pack)
    blocking = [fork["id"] for fork in facts["forks"] if fork["blocking"]]
    unpinned = facts["pins"]["missing_ids"] + facts["pins"]["stale_ids"]
    if facts.get("abandoned"):
        return "удали папку изменения или сними abandoned"
    if pack.get("behind") or pack.get("changed_inputs"):
        return f"пересобери: `sayso rebuild {pack['path']}`"
    if pack.get("stale_items"):
        return f"перепроверь пункты {ids_text(pack['stale_items'])} и пересобери: `sayso rebuild {pack['path']}`"
    if base.get("moved"):
        return "ветка перенесена, base в change.yaml старый: обнови base и прогони `sayso rebase-check`"
    if pack.get("open_rounds"):
        return f"разбери пачку: `sayso rounds pending --inputs {pack['path']} --by <сессия>`"
    if facts.get("outside_touches"):
        return f"задета capability {ids_text(facts['outside_touches'])} вне touches: открой развилку или добавь в touches"
    if blocking:
        return f"ждёт владельца: {ids_text(blocking)}{hint}"
    if hint and facts["counts"]["scenarios"]["unsigned"]:
        return f"ждёт владельца: сценариев без подписи {facts['counts']['scenarios']['unsigned']}{hint}"
    if facts["reworks"]:
        return f"переделка по {', '.join(facts['reworks'])}, затем `sayso task-pack … --rework-done {','.join(facts['reworks'])}`"
    unproven = pack.get("unproven") or {}
    if unproven.get("mutations") or unproven.get("judge"):
        return (f"тесты high в очереди без доказательства: прогони мутации ({len(unproven['mutations'])}) и судью "
                f"({len(unproven['judge'])}), пересобери пакет с `--mutations` и `--judge`")
    if unpinned:
        return f"подпись тестов: {ids_text(unpinned)}{hint}"
    if facts["gate"]["verdict"] != "pass":
        return f"долг: {facts['gate']['total']}, см. `sayso gate --spec {facts['spec']}`"
    if base.get("main_ahead"):
        return (f"основная ветка ушла вперёд (коммитов: {base['main_ahead']}, файлов ветки задето: {base['overlap']}): "
                "перенеси ветку, см. «Ребейз» в spec-format.md")
    return "готово к мержу"


def status(spec_dir, pack=None, saved=None, run_verify=False):
    saved = saved or {}
    draft = gate.load_spec(spec_dir)
    signed = {entry.get("id"): entry for entry in gate.read_list(spec_dir / "approvals.yaml")}
    states = approvals.branch_states(draft, signed, approvals.exclusive_pairs(draft["scenario"]))
    pinned = gate.read_list(spec_dir / pins.PINS_FILE)
    rework_done = {item.strip() for item in (saved.get("rework_done") or "").split(",") if item.strip()}
    lock = task_pack.test_lock(draft, signed, rework_done)
    mark = approvals.abandoned(draft["change"])
    compare = Path(saved["verify"]) / "compare.yaml" if saved.get("verify") else None
    result = gate.assess(spec_dir, compare=compare if compare and compare.exists() else None,
                         mutations=saved.get("mutations") or None, run_verify=run_verify, repo=saved.get("repo"))
    failed = gate.verification_debt(result.get("verified") or result.get("last_verified", []))
    records = {record["id"]: record for record in gate.read_list(spec_dir / approvals.PRODUCT_FILE)}
    products = task_pack.product_items(draft, signed, records)
    facts = {"spec": str(spec_dir), "task": draft["change"].get("task") or spec_dir.name, "mode": draft["change"].get("mode") or "full",
             **({"abandoned": mark} if mark else {}),
             "counts": spec_facts(draft, signed, states, failed), "forks": open_forks(draft, signed),
             "reworks": lock["open_reworks"], "tests_locked": lock["tests_locked"],
             "product_questions": products, "provisional": [item for item in products if item["status"] != "closed"],
             "verification_queue": verification_queue(draft, signed, read_pack_object(pack / "verdicts.json") if pack else {}),
             "pins": pin_facts(draft, signed, states, pinned),
             **({"pack": pack_facts(pack, saved, bool(mark))} if pack else {}),
             "gate": result}
    facts.update(outside_touches(draft["change"], saved, spec_dir.resolve().name))
    facts.update(merged_facts(spec_dir))
    facts.update(base_facts(draft["change"], saved, bool(mark)))
    implementing = ((spec_dir / pins.PINS_FILE).exists() or bool(saved.get("journal") and Path(saved["journal"]).exists())
                    or bool(pack and not saved.get("journal") and pin_pack.task_journal(draft, None)))
    return {**facts, "phase": phase(facts, signed, implementing), "next": next_step(facts)}


def chat_line(found):
    if not found["allowed"]:
        return f"Подпись в чате: нельзя — {found['reason']}"
    tests = f", тестов по доказательствам {found['tests']}" if found["tests"] else ""
    return f"Подпись в чате: можно — {found['reason']}{tests}"


def report(facts):
    counts, pinned, pack = facts["counts"], facts["pins"], facts.get("pack")
    scenarios, decisions, assumptions = counts["scenarios"], counts["decisions"], counts["assumptions"]
    lines = [f"{facts['task']} · {facts['mode']} · {facts['phase']}",
             *([approvals.abandoned_text(facts["abandoned"])] if facts.get("abandoned") else []), f"Спека: {facts['spec']}",
             f"Сценарии: {scenarios['total']}, подписано {scenarios['signed']}, без подписи {scenarios['unsigned']}, guard {scenarios['guard']}",
             f"Развилки: {decisions['total']}, подписано {decisions['signed']}, открыто {decisions['open']}",
             f"Допущения: {assumptions['total']}, high без подтверждения {assumptions['high_unconfirmed']}"]
    for fork in facts["forks"]:
        marks = ", ".join(mark for mark in ("блокирует" if fork["blocking"] else "",
                                            f"реализовано {fork['implemented']}" if fork["implemented"] else "") if mark)
        lines.append(f"Открыта {fork['id']}: {fork['title']}{f' ({marks})' if marks else ''}")
    for check in facts.get("verification_queue", []):
        action = "опровергнуто, требуется исправление" if check["outcome"] == "contradicted" else "требует проверки"
        details = [str(value) for value in (check.get("environment") or check.get("verify_by"), check.get("owner"),
                                             check.get("blocked_by"), check.get("expected")) if value]
        lines.append(f"Проверки · {check['id']} · {action} · " + " · ".join([str(check.get("claim") or check.get("system") or ""), *details]))
    if facts["reworks"]:
        lines.append(f"Переделки: {', '.join(facts['reworks'])}")
    if facts["tests_locked"]:
        lines.append("Подпись тестов закрыта до развилок и переделок")
    for item in facts["provisional"]:
        lines.append(f"Предварительно {item['id']} ({item['status']}): {item['question']}")
    if pinned["signed"] or pinned["stale"] or pinned["missing"]:
        parts = [f"подписано {pinned['signed']}",
                 *([f"по судье {pinned['judged']}"] if pinned["judged"] else []),
                 *([f"stale {pinned['stale']}: {ids_text(pinned['stale_ids'])}"] if pinned["stale"] else []),
                 *([f"без подписи {pinned['missing']}: {ids_text(pinned['missing_ids'])}"] if pinned["missing"] else [])]
        lines.append(f"Тесты high: {', '.join(parts)}")
    if pack:
        lines.append(f"Пакет: {pack['path']}, собран на {pack['head'][:9] or '?'}, HEAD {pack['worktree_head'][:9]}"
                     f"{' — отстал' if pack['behind'] else ''}")
        if pack["stale_items"]:
            lines.append(f"Устарели пункты: {ids_text(pack['stale_items'])}")
        if pack.get("changed_inputs"):
            lines.append(f"Входы пакета изменились: {', '.join(pack['changed_inputs'])}")
            lines.extend(pack["changed_inputs"][key] for key in ("manifest", "page", "error") if key in pack["changed_inputs"])
        if pack["unproven"]["mutations"] or pack["unproven"]["judge"]:
            lines.append(f"Тесты high в очереди без доказательства: мутации не прогонялись — {len(pack['unproven']['mutations'])}, "
                         f"нет ни мутации, ни судьи — {len(pack['unproven']['judge'])}")
        if (pack["last_answer"] or {}).get("problems"):
            lines.append(f"Ответ на раунд {pack['last_answer']['round']} с ошибками: {'; '.join(pack['last_answer']['problems'])}")
        if pack["open_rounds"]:
            lines.append(f"Пачки без ответа: {', '.join(map(str, pack['open_rounds']))}")
        if pack["listening"]:
            lines.append("Раунды ждёт сессия агента: sayso rounds pending --wait")
        if pack["unread_answers"]:
            lines.append(f"Ответов, не открытых владельцем: {pack['unread_answers']}")
        lines.append(chat_line(pack["chat"]))
        if coverage := pack.get("test_coverage"):
            lines.append(test_coverage.summary(coverage, coverage["path"]))
        for check in pack.get("validation", {}).values():
            if check["errors"] or check["warnings"]:
                lines.append(f"Ошибок {check['errors']}, предупреждений {check['warnings']} — {check['path']}")
        if pack.get("weakening"):
            explained = pack.get("weakening_explained")
            lines.append(f"Ослаблены тесты в файлах: {pack['weakening']}{f' (объяснено автоматически находок: {explained})' if explained else ''}")
    if (handoff := facts.get("handoff")) and handoff["state"] != "current":
        lines.append(f"Сводка передачи {handoff['path']}: {handoff['reason']}")
    if facts.get("merged_without_capability"):
        lines.append("Влитые задачи без capability в change.yaml, читаются под именем задачи: "
                     + ", ".join(f"{item['task']} → {item['capability']}" for item in facts["merged_without_capability"]))
    if facts.get("uncompressed"):
        lines.append(f"Влитых задач, не сжатых в capability: {len(facts['uncompressed'])} ({ids_text(facts['uncompressed'])}) — "
                     "уборка отдельным коммитом на свежей основной ветке: `sayso archive --merged`")
    if facts.get("outside_touches"):
        lines.append(f"Задеты capability вне touches: {', '.join(facts['outside_touches'])}")
    if facts.get("outside_touches_error"):
        lines.append(f"Задетые capability не посчитаны: {facts['outside_touches_error']}")
    base = facts.get("base") or {}
    if base.get("moved"):
        lines.append(f"Ветка перенесена: base {base['sha'][:9]} не предок HEAD")
    if base.get("main_ahead"):
        lines.append(f"{base['main']} впереди, коммитов: {base['main_ahead']}, файлов ветки задето: {base['overlap']}")
    if facts.get("base_error"):
        lines.append(f"Отставание от основной ветки не посчитано: {facts['base_error']}")
    lines.append(f"Долг: {facts['gate']['total']} ({facts['gate']['verdict']})")
    for check in facts["gate"].get("verified", []):
        if not check["ok"]:
            lines.append(f"Проверка {check['id']} не прошла — {check['tail']}")
    lines += gate.historical_checks(facts["gate"]) + gate.scope_report(facts["gate"]["scope"]) + gate.waiver_report(facts["gate"]["inactive_waivers"])
    lines.append(f"Дальше: {facts['next']}")
    return "\n".join(lines)


def main(argv=None, prog=None):
    parser = argparse.ArgumentParser(prog=prog, description="Состояние задачи по спеке и пакету: фаза, что ждёт владельца и исполнителя, что дальше")
    parser.add_argument("--spec", help="каталог спеки изменения spec/changes/KO-<n>; по умолчанию — из pack.yaml пакета")
    parser.add_argument("--pack", help="каталог пакета задачи с pack.yaml")
    parser.add_argument("--json", action="store_true", help="факты JSON в stdout вместо текста")
    parser.add_argument("--verify", action="store_true", help="выполнить verify.command допущений и включить результаты в сводку")
    parser.add_argument("--check-fresh", action="store_true", help="код 1 для устаревшего пакета или существующей устаревшей сводки handoff.json")
    handoff = parser.add_mutually_exclusive_group()
    handoff.add_argument("--write-handoff", action="store_true", help="записать handoff.json свежего пакета, запустив проверки допущений")
    handoff.add_argument("--check-handoff", action="store_true", help="код 1, если handoff.json отсутствует или устарел")
    args = parser.parse_args(argv)
    if not args.spec and not args.pack:
        parser.error("нужен --spec или --pack")
    if args.check_fresh and not args.pack:
        parser.error("--check-fresh требует --pack")
    if (args.write_handoff or args.check_handoff) and not args.pack:
        parser.error("проверка или запись handoff требует --pack")
    try:
        pack = Path(args.pack).resolve() if args.pack else None
        saved = rebuild.load(pack) if pack else {}
        if pack and not all(isinstance(saved.get(key), str) and saved[key] for key in ("repo", "spec")):
            raise ValueError(f"{pack / task_pack.PACK_ARGS}: нужны пути repo и spec")
        spec = args.spec or saved.get("spec")
        if not spec:
            raise ValueError(f"{pack / task_pack.PACK_ARGS}: нет spec")
        if (args.check_fresh or args.write_handoff or args.check_handoff) and Path(spec).resolve() != Path(saved["spec"]).resolve():
            raise ValueError("для проверки свежести нужна спека, указанная в pack.yaml")
        facts = status(Path(spec), pack, saved, run_verify=args.verify or args.write_handoff)
        stale = pack_stale(facts.get("pack") or {})
        if pack and ((pack / HANDOFF).exists() or args.write_handoff or args.check_handoff):
            existing = rounds.read_complete_json(pack / HANDOFF)
            facts["handoff"] = handoff_state(pack, facts, existing)
            if args.write_handoff and not stale:
                write_handoff(pack, facts, existing)
    except (OSError, ValueError, KeyError, yaml.YAMLError, subprocess.CalledProcessError) as error:
        print(f"status: {error}", file=sys.stderr)
        return 2
    print(json.dumps(facts, ensure_ascii=False, indent=1) if args.json else report(facts))
    handoff = (facts.get("handoff") or {}).get("state")
    return int((args.check_fresh and (stale or handoff == "stale")) or (args.write_handoff and stale)
               or (args.check_handoff and handoff != "current"))


if __name__ == "__main__":
    sys.exit(main())
