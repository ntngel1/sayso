import argparse
from collections import Counter
from datetime import datetime, timezone
import fcntl
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import time

import yaml

from sayso import approvals, config, pins, rounds, task_pack, triage
from sayso.mutations import stop_process

WAIVERS_FILE = "waivers.yaml"
VERIFY_TIMEOUT = 60
CATEGORIES = {
    "forks": "Развилки без действующей подписи",
    "unsigned": "Сценарии без действующей подписи",
    "provisional": "Предварительные подписи",
    "hidden": "Скрытое поведение и новые решения",
    "survived": "Выжившие мутации",
    "assumptions_high": "Непроверенные допущения high",
    "unpinned_high": "Тесты high-сценариев без подписи",
}
SPEC_CATEGORIES = [key for key in CATEGORIES if key not in ("hidden", "survived")]


def entries(data, source):
    if data is None:
        return []
    if not isinstance(data, list) or not all(isinstance(entry, dict) for entry in data):
        raise ValueError(f"{source}: ожидается список записей")
    return data


def read_list(path):
    return entries(yaml.safe_load(path.read_text()), path) if path.exists() else []


def load_spec(spec_dir):
    if not spec_dir.is_dir():
        raise ValueError(f"{spec_dir}: каталога спеки нет")
    draft = approvals.load_draft(spec_dir)
    for kind, name in approvals.DRAFT_FILES.items():
        draft[kind] = entries(draft[kind], spec_dir / name)
    return draft


def point(item, **fields):
    return {"id": item.get("id"), "title": approvals.flat(item.get("title")), **fields}


def forks(draft, signed):
    """Развилка закрыта действующей подписью с выбором или вердиктом; отменённая другим решением — не долг."""
    return [point(decision) for decision in draft["decision"] if not decision.get("superseded_by")
            and not {"chosen", "verdict"} & set(approvals.current_signature(signed, "decision", decision) or {})]


def unsigned(draft, signed, states):
    """Guard описывает то, что уже работает, а сценарий выпавшей ветви подписи не требует."""
    return [point(scenario) for scenario in draft["scenario"] if scenario.get("kind") != "guard"
            and states.get(scenario["id"], ("",))[0] != "dropped" and not approvals.current_signature(signed, "scenario", scenario)]


def provisional(draft, signed, records=()):
    return [point(item, question=item["question"])
            for item in task_pack.product_items(draft, signed, {record["id"]: record for record in records})
            if item["status"] != "closed"]


def assumptions_high(draft, signed, failed=()):
    """Долг по правилу `approvals.assumption_debt`; проваленная проверка `verify` сильнее и статуса, и подписи."""
    debt = []
    for assumption in draft["assumption"]:
        if assumption.get("severity") == "high" and assumption.get("id") in failed:
            debt.append(point(assumption, status=assumption.get("status"), verify=failed[assumption["id"]]))
        elif approvals.assumption_debt(assumption, approvals.current_signature(signed, "assumption", assumption)):
            problem = approvals.observation_problem(assumption)
            debt.append(point(assumption, status=approvals.assumption_outcome(assumption), **({"reason": problem} if problem else {})))
    return debt


def run_check(command, expect, cwd):
    """Команда — в своей группе процессов: по таймауту гасится вся группа, иначе потомки держат вывод открытым."""
    try:
        with subprocess.Popen(["/bin/sh", "-c", command], cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, errors="replace", start_new_session=True) as process:
            try:
                stdout, stderr = process.communicate(timeout=VERIFY_TIMEOUT)
            except subprocess.TimeoutExpired:
                stop_process(process)
                return False, f"таймаут {VERIFY_TIMEOUT} с"
    except OSError as error:
        return False, str(error)
    ok = process.returncode == 0 and (expect is None or str(expect) in stdout)
    tail = "\n".join((stdout + stderr).splitlines()[-3:])
    if not ok and not tail.strip():
        tail = f"код завершения {process.returncode}" if process.returncode else f"в stdout нет «{expect}»"
    return ok, tail


def verify(draft, cwd):
    checks = []
    assumptions = [item for item in draft["assumption"] if item.get("verify") is not None]
    ids = set()
    for assumption in assumptions:
        spec = assumption["verify"]
        item_id = assumption.get("id")
        if not isinstance(item_id, str) or not item_id.strip() or item_id in ids:
            raise ValueError("assumptions.yaml: для каждой проверки нужен уникальный строковый id")
        ids.add(item_id)
        if not isinstance(spec, dict) or not isinstance(spec.get("command"), str) or not spec["command"].strip():
            raise ValueError(f"assumptions.yaml:{assumption.get('id')}: verify без command")
    for assumption in assumptions:
        spec = assumption["verify"]
        started = time.monotonic()
        ok, tail = run_check(spec["command"], spec.get("expect"), cwd)
        checks.append({"id": assumption.get("id"), "ok": ok, "took": round(time.monotonic() - started, 1), "tail": tail,
                       "checked_at": datetime.now(timezone.utc).isoformat(), "fingerprint": check_fingerprint(assumption, cwd)})
    return checks


def check_fingerprint(item, cwd):
    return fingerprint("verify", str(Path(cwd).resolve()), item)


def verification_results(spec_dir, draft, repo, run):
    spec = spec_dir.resolve()
    try:
        root = config.repo_root(spec)
        cwd = repo or root
    except (OSError, subprocess.CalledProcessError):
        root = spec
        try:
            cwd = repo or config.repo_root()
        except (OSError, subprocess.CalledProcessError):
            cwd = spec
    path = root / "local/verification/sayso" / spec.relative_to(root) / "last.json"
    if run:
        if not path.exists() and not any(item.get("verify") is not None for item in draft["assumption"]):
            return []
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if read_list(spec_dir / approvals.DRAFT_FILES["assumption"]) != draft["assumption"]:
                raise ValueError("Допущения изменились до запуска проверки, повторите --verify")
            checks = verify(draft, cwd)
            rounds.write_json(path, {"version": 1, "checks": checks})
        return checks
    if not path.exists():
        return []
    snapshot = rounds.read_complete_json(path)
    if not isinstance(snapshot, dict) or snapshot.get("version") != 1 or not isinstance(snapshot.get("checks"), list):
        raise ValueError(f"{path}: повреждены результаты verify, повторите --verify")
    current = {item["id"]: item for item in draft["assumption"]}
    checks, seen = [], set()
    for check in snapshot["checks"]:
        if (not isinstance(check, dict) or not isinstance(check.get("id"), str) or not isinstance(check.get("ok"), bool)
                or not check["id"].strip() or check["id"] in seen or not re.fullmatch(r"[0-9a-f]{64}", str(check.get("fingerprint")))
                or not isinstance(check.get("tail"), str)):
            raise ValueError(f"{path}: повреждена запись verify, повторите --verify")
        try:
            if datetime.fromisoformat(check["checked_at"]).tzinfo is None:
                raise ValueError
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError(f"{path}: повреждена дата проверки, повторите --verify") from error
        seen.add(check["id"])
        item = current.get(check["id"])
        if item is not None:
            checks.append({**check, "stale": True} if check["fingerprint"] != check_fingerprint(item, cwd) else check)
    return checks


def verification_debt(checks):
    return {check["id"]: "stale" if check.get("stale") else "failed" for check in checks if check.get("stale") or not check["ok"]}


def historical_checks(report):
    lines = []
    for check in report.get("last_verified", []):
        result = "прошла" if check["ok"] else "не прошла"
        detail = f" — {check['tail'].splitlines()[0]}" if not check["ok"] and check["tail"].strip() else ""
        stale = " · нужна повторная проверка: утверждение или условия проверки изменились" if check.get("stale") else ""
        lines.append(f"Последняя проверка {check['id']} {result} ({check['checked_at']}){detail}{stale}")
    return lines


def unpinned_high(draft, signed, states, pinned):
    """Тело теста против worktree сверяют `rebuild` и `approve`: здесь действует их пометка `stale`. Снятому сценарию тест не нужен."""
    approved = {entry.get("scenario") for entry in pinned if entry.get("verdict") == "approved" and not entry.get("stale")}
    return [point(scenario) for scenario in draft["scenario"]
            if scenario.get("risk") == "high" and scenario.get("kind") != "guard" and scenario["id"] not in approved and not approvals.retired_of(scenario)
            and states.get(scenario["id"], ("",))[0] != "dropped"
            and (approvals.current_signature(signed, "scenario", scenario) or {}).get("verdict") == "approved"]


def compare_items(path):
    data = yaml.safe_load(Path(path).read_text()) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: ожидается compare.yaml со списками claims и decisions")
    return [(key, item) for key in ("claims", "decisions") for item in entries(data.get(key), f"{path}: {key}")]


def fingerprint(category, source, item):
    text = json.dumps({"category": category, "source": source, "debt": item}, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(text.encode()).hexdigest()


def bound(category, source, item):
    return {**item, "fingerprint": fingerprint(category, source, item)}


def hidden(items):
    return [bound("hidden", {"kind": key, "item": item},
                  {"id": item.get("id"), "title": approvals.flat(item.get("note")), "status": item.get("status")})
            for key, item in items if item.get("status") == ("hidden" if key == "claims" else "new")]


def mutation_point(item):
    return {"id": item.get("id"), "title": approvals.flat(item.get("claim")), "status": item.get("status"),
            **{key: item[key] for key in ("class", "why") if item.get(key)}}


def survived(items):
    """Выжившая с классом equivalent, diagnostic или runner разобрана и долгом не считается."""
    return [bound("survived", {key: value for key, value in item.items() if key not in ("passed", "failed", "killers")}, mutation_point(item))
            for item in items if triage.is_debt(item)]


def triaged(items):
    return [mutation_point(item) for item in items
            if item.get("status") != "killed" and not triage.is_debt(item)]


def load_waivers(path):
    waivers = read_list(path)
    for waiver in waivers:
        if not waiver.get("id") or not approvals.flat(waiver.get("reason")):
            raise ValueError(f"{path}: waiver {waiver.get('id', '?')} без id или reason")
        if waiver.get("category") is not None and (not isinstance(waiver["category"], str) or waiver["category"] not in CATEGORIES):
            raise ValueError(f"{path}: waiver {waiver['id']}: category должна быть одной из {', '.join(CATEGORIES)}")
        value = waiver.get("fingerprint")
        if value is not None and (not isinstance(value, str) or len(value) != 64 or any(char not in "0123456789abcdef" for char in value)):
            raise ValueError(f"{path}: waiver {waiver['id']}: скопируйте fingerprint из текущего `sayso gate --json`")
        waiver["reason"] = approvals.flat(waiver["reason"])
        if waiver.get("at") is not None:
            waiver["at"] = str(waiver["at"])
    return waivers


def debt(draft, signed, pinned, compared=(), mutated=(), failed=(), products=()):
    states = approvals.branch_states(draft, signed, approvals.exclusive_pairs(draft["scenario"]))
    found = {"forks": forks(draft, signed), "unsigned": unsigned(draft, signed, states), "provisional": provisional(draft, signed, products),
             "hidden": hidden(compared), "survived": survived(mutated),
             "assumptions_high": assumptions_high(draft, signed, failed),
             "unpinned_high": unpinned_high(draft, signed, states, pinned)}
    sources = {item.get("id"): {"kind": kind, "item": item} for kind in approvals.DRAFT_FILES for item in draft[kind]}
    for category in SPEC_CATEGORIES:
        for index, item in enumerate(found[category]):
            source = sources[item["id"]]
            if category == "provisional":
                source = {**source, "signature": {key: value for key, value in signed.get(item["id"], {}).items() if key not in ("by", "at", "hash")}}
            if category == "unpinned_high":
                source = {**source, "pins": [{key: entry.get(key) for key in ("test", "body_hash", "verdict", "stale")}
                                             for entry in pinned if entry.get("scenario") == item["id"]]}
            found[category][index] = bound(category, source, item)
    return found


def verdict(found, waivers):
    """Waiver не снимает долг, а смягчает вердикт: пункт остаётся в выводе."""
    current = [{"id": item["id"], "category": category, "fingerprint": item["fingerprint"]}
               for category, items in found.items() for item in items]
    waived, inactive = [], []
    for waiver in waivers:
        target = {key: waiver.get(key) for key in ("id", "category", "fingerprint")}
        if target in current:
            waived.append({**target, "reason": waiver["reason"]})
        else:
            matches = [item for item in current if item["id"] == waiver["id"]]
            state = "legacy" if not waiver.get("category") or not waiver.get("fingerprint") else "stale" if matches else "unmatched"
            inactive.append({**waiver, "status": state, "current": matches})
    covered = [{key: item[key] for key in ("id", "category", "fingerprint")} for item in waived]
    result = "pass" if not current else "concerns" if all(item in covered for item in current) else "fail"
    return {"verdict": result, "total": len(current), "debt": found, "waived": waived, "inactive_waivers": inactive}


def source_scope(path, items):
    return {"status": "absent" if not path.exists() else "checked" if items else "empty", "items": items}


def scope(spec_dir, compare, mutations, run_verify, abandoned=False):
    result = {"spec": {"source": str(spec_dir), "categories": SPEC_CATEGORIES},
              "compare": {"source": str(compare) if compare else None, "categories": ["hidden"]},
              "mutations": {"source": str(mutations) if mutations else None, "categories": ["survived"]}, "verify": {"requested": run_verify}}
    if abandoned:
        return {key: {**value, "status": "skipped_abandoned"} for key, value in result.items()}
    result["spec"]["status"] = "checked"
    for key in ("compare", "mutations", "verify"):
        result[key].update(status="not_requested" if key == "verify" else "not_provided", items=None)
    return result


def scope_report(scope):
    lines = ["Область проверок:"]
    for key, label in (("spec", "спека"), ("compare", "compare (hidden)"), ("mutations", "мутации (survived)"), ("verify", "verify")):
        check = scope[key]
        status = {"checked": "проверено", "empty": "проверено, пусто", "saved": "результаты прошлого запуска, команды не выполнялись", "not_provided": "не передано — не проверялось",
                  "not_requested": "не запрошено — команды не выполнялись", "skipped_abandoned": "пропущено: задача брошена"}[check["status"]]
        detail = ""
        if key == "spec" and check.get("sources"):
            detail = "; " + ", ".join(f"{name}: {'отсутствует' if source['status'] == 'absent' else source['items']}"
                                      for name, source in check["sources"].items())
        elif check.get("items") is not None:
            detail = f"; записей {check['items']}"
        if check.get("source"):
            detail += f"; источник {check['source']}"
        lines.append(f"  {label}: {status}{detail}")
    return lines


def waiver_report(waivers):
    lines = []
    for waiver in waivers:
        state = {"legacy": "legacy: нет category или fingerprint", "stale": "устарел: категория или содержание изменились",
                 "unmatched": "нет совпадающего долга в этом запуске"}[waiver["status"]]
        lines.append(f"Waiver {waiver['id']} не действует ({state}); прежняя причина: {waiver['reason']}")
        for item in waiver["current"]:
            lines.append(f"  Владелец: перепроверьте пункт и, только если принимаете текущий долг, обновите waivers.yaml: "
                         f"id={item['id']}, category={item['category']}, fingerprint={item['fingerprint']}; заново укажите by, at, reason")
        if not waiver["current"]:
            lines.append("  Владелец: запустите gate с нужными --compare/--mutations/--verify и проверьте долг; не продлевайте waiver автоматически")
    return lines


def report(result):
    reasons = {(waiver["category"], waiver["id"], waiver["fingerprint"]): waiver["reason"] for waiver in result["waived"]}
    lines = [f"Вердикт: {result['verdict']}, долг {result['total']}, под waiver {len(reasons)}", *scope_report(result["scope"])]
    for category, items in result["debt"].items():
        if items:
            lines.append(f"{CATEGORIES[category]} ({len(items)}):")
            for item in items:
                text = ", ".join(part for part in (item.get("status") if category == "survived" else "", triage.class_text(item),
                                                   "опровергнуто" if category == "assumptions_high" and item.get("status") == "contradicted" else "",
                                                   item.get("reason") if category == "assumptions_high" else "",
                                                   {"failed": "проверка не прошла", "stale": "нужна повторная проверка"}.get(item.get("verify"), ""), item["title"]) if part)
                reason = reasons.get((category, item["id"], item["fingerprint"]))
                waiver = f" — waiver: {reason}" if reason else ""
                lines.append(f"  {item['id']}  {text}{waiver} [category={category}, fingerprint={item['fingerprint']}]")
    lines += waiver_report(result["inactive_waivers"])
    if result.get("triaged"):
        lines.append(f"Выжившие мутации с классом, не долг ({len(result['triaged'])}):")
        lines += [f"  {item['id']}  {item['status']}, {triage.class_text(item)}, {item['title']}" for item in result["triaged"]]
    if result.get("verified"):
        lines.append(f"Проверки допущений ({len(result['verified'])}):")
        lines += [f"  {check['id']}  {'ok' if check['ok'] else 'не прошла: ' + check['tail'].splitlines()[0]}" for check in result["verified"]]
    return "\n".join(lines + historical_checks(result))


def assess(spec_dir, compare=None, mutations=None, run_verify=False, repo=None):
    draft = load_spec(spec_dir)
    if approvals.abandoned(draft["change"]):
        return {"verdict": "pass", "total": 0, "debt": {}, "waived": [], "inactive_waivers": [], "abandoned": True,
                "scope": scope(spec_dir, compare, mutations, run_verify, abandoned=True)}
    records = read_list(spec_dir / "approvals.yaml")
    products = read_list(spec_dir / approvals.PRODUCT_FILE)
    signed = {entry.get("id"): entry for entry in records}
    pinned = read_list(spec_dir / pins.PINS_FILE)
    waivers = load_waivers(spec_dir / WAIVERS_FILE)
    compared = compare_items(compare) if compare else []
    mutated = list(task_pack.mutation_items(mutations).values()) if mutations else []
    checks = verification_results(spec_dir, draft, repo, run_verify)
    failed = verification_debt(checks)
    result = verdict(debt(draft, signed, pinned, compared, mutated, failed, products), waivers)
    result["scope"] = scope(spec_dir, compare, mutations, run_verify)
    counts = {name: len(draft[kind]) for kind, name in approvals.DRAFT_FILES.items()}
    counts.update({"approvals.yaml": len(records), pins.PINS_FILE: len(pinned), WAIVERS_FILE: len(waivers), approvals.PRODUCT_FILE: len(products)})
    result["scope"]["spec"]["sources"] = {name: source_scope(spec_dir / name, count) for name, count in counts.items()}
    for key, provided, items in (("compare", compare, compared), ("mutations", mutations, mutated), ("verify", run_verify, checks)):
        if provided:
            result["scope"][key].update(status="checked" if items else "empty", items=len(items))
    if run_verify:
        result["verified"] = checks
    elif checks:
        result["last_verified"] = checks
        result["scope"]["verify"].update(status="saved", items=len(checks))
    if mutations:
        result["triaged"] = triaged(mutated)
        result["mutation_counts"] = dict(Counter(item.get("status") or "unknown" for item in mutated))
    return result


def main(argv=None, prog=None):
    parser = argparse.ArgumentParser(prog=prog, description="Долг решений изменения и вердикт pass | concerns | fail для хука, pre-commit и CI")
    parser.add_argument("--spec", required=True, help="каталог спеки изменения spec/changes/KO-<n>; waiver — в waivers.yaml рядом с approvals.yaml")
    parser.add_argument("--compare", help="compare.yaml сверки: утверждения hidden и решения new")
    parser.add_argument("--mutations", help="результаты мутаций: mutations.json или каталоги с ними через запятую")
    parser.add_argument("--verify", action="store_true", help=f"выполнить verify.command допущений из корня репозитория, таймаут {VERIFY_TIMEOUT} с на команду")
    parser.add_argument("--out", help="записать вердикт JSON в файл")
    parser.add_argument("--json", action="store_true", help="вердикт JSON в stdout вместо текста")
    parser.add_argument("--fail-on", choices=("fail", "concerns"), default="fail", help="с какого вердикта код 1; по умолчанию fail")
    args = parser.parse_args(argv)
    spec_dir = Path(args.spec)
    try:
        mark = approvals.abandoned(load_spec(spec_dir)["change"])
        result = assess(spec_dir, args.compare, args.mutations, args.verify)
    except (OSError, ValueError, yaml.YAMLError) as error:
        print(f"gate: {error}", file=sys.stderr)
        return 2
    text = json.dumps(result, ensure_ascii=False, indent=1)
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(text + "\n")
    print(text if args.json else f"{approvals.abandoned_text(mark)} — проверки долга пропущены\n{report(result)}" if mark else report(result))
    failing = ("fail", "concerns") if args.fail_on == "concerns" else ("fail",)
    return 1 if result["verdict"] in failing else 0


if __name__ == "__main__":
    sys.exit(main())
