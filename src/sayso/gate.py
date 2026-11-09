import argparse
import json
from pathlib import Path
import subprocess
import sys
import time

import yaml

from sayso import approvals, config, pins, task_pack, triage
from sayso.mutations import stop_process

WAIVERS_FILE = "waivers.yaml"
VERIFY_TIMEOUT = 60
ABANDONED = {"verdict": "pass", "total": 0, "debt": {}, "waived": [], "abandoned": True}
CATEGORIES = {
    "forks": "Развилки без действующей подписи",
    "unsigned": "Сценарии без действующей подписи",
    "provisional": "Предварительные подписи",
    "hidden": "Скрытое поведение и новые решения",
    "survived": "Выжившие мутации",
    "assumptions_high": "Непроверенные допущения high",
    "unpinned_high": "Тесты high-сценариев без подписи",
}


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


def provisional(draft, signed):
    return [point(item, question=approvals.flat(entry.get("question"))) for kind in approvals.DRAFT_FILES for item in draft[kind]
            for entry in [approvals.current_signature(signed, kind, item)] if entry and entry.get("provisional")]


def assumptions_high(draft, signed, failed=()):
    """Принятый риск закрывает допущение только подписью `approved` по текущему тексту; проваленная проверка `verify` сильнее и статуса, и подписи."""
    debt = []
    for assumption in draft["assumption"]:
        if assumption.get("severity") != "high":
            continue
        if assumption.get("id") in failed:
            debt.append(point(assumption, status=assumption.get("status"), verify="failed"))
            continue
        if assumption.get("status") == "confirmed":
            continue
        verdict = (approvals.current_signature(signed, "assumption", assumption) or {}).get("verdict")
        if verdict == "rejected" or (verdict == "approved" and assumption.get("verify_by") == "accept-risk"):
            continue
        debt.append(point(assumption, status=assumption.get("status")))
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
    for assumption in draft["assumption"]:
        spec = assumption.get("verify")
        if spec is None:
            continue
        if not isinstance(spec, dict) or not isinstance(spec.get("command"), str) or not spec["command"].strip():
            raise ValueError(f"assumptions.yaml:{assumption.get('id')}: verify без command")
        started = time.monotonic()
        ok, tail = run_check(spec["command"], spec.get("expect"), cwd)
        checks.append({"id": assumption.get("id"), "ok": ok, "took": round(time.monotonic() - started, 1), "tail": tail})
    return checks


def verify_dir(spec_dir):
    try:
        return config.repo_root()
    except (OSError, subprocess.CalledProcessError):
        return spec_dir


def unpinned_high(draft, signed, states, pinned):
    """Тело теста против worktree сверяют `rebuild` и `approve`: здесь действует их пометка `stale`. Снятому сценарию тест не нужен."""
    approved = {entry.get("scenario") for entry in pinned if entry.get("verdict") == "approved" and not entry.get("stale")}
    return [point(scenario) for scenario in draft["scenario"]
            if scenario.get("risk") == "high" and scenario.get("kind") != "guard" and scenario["id"] not in approved and not approvals.retired_of(scenario)
            and states.get(scenario["id"], ("",))[0] != "dropped"
            and (approvals.current_signature(signed, "scenario", scenario) or {}).get("verdict") == "approved"]


def hidden(path):
    data = yaml.safe_load(Path(path).read_text()) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: ожидается compare.yaml со списками claims и decisions")
    return [{"id": item.get("id"), "title": approvals.flat(item.get("note")), "status": status}
            for key, status in (("claims", "hidden"), ("decisions", "new"))
            for item in entries(data.get(key), f"{path}: {key}") if item.get("status") == status]


def mutation_point(item):
    return {"id": item.get("id"), "title": approvals.flat(item.get("claim")), "status": item.get("status"),
            **{key: item[key] for key in ("class", "why") if item.get(key)}}


def survived(paths):
    """Выжившая с классом equivalent, diagnostic или runner разобрана и долгом не считается."""
    return [mutation_point(item) for item in task_pack.mutation_items(paths).values() if triage.is_debt(item)]


def triaged(paths):
    return [mutation_point(item) for item in task_pack.mutation_items(paths).values()
            if item.get("status") != "killed" and not triage.is_debt(item)]


def load_waivers(path):
    waivers = read_list(path)
    for waiver in waivers:
        if not waiver.get("id") or not approvals.flat(waiver.get("reason")):
            raise ValueError(f"{path}: waiver {waiver.get('id', '?')} без id или reason")
    return {waiver["id"]: approvals.flat(waiver["reason"]) for waiver in waivers}


def debt(spec_dir, compare=None, mutations=None, failed=()):
    draft = load_spec(spec_dir)
    signed = {entry.get("id"): entry for entry in read_list(spec_dir / "approvals.yaml")}
    states = approvals.branch_states(draft, signed, approvals.exclusive_pairs(draft["scenario"]))
    return {"forks": forks(draft, signed), "unsigned": unsigned(draft, signed, states), "provisional": provisional(draft, signed),
            "hidden": hidden(compare) if compare else [], "survived": survived(mutations) if mutations else [],
            "assumptions_high": assumptions_high(draft, signed, failed),
            "unpinned_high": unpinned_high(draft, signed, states, read_list(spec_dir / pins.PINS_FILE))}


def verdict(found, waivers):
    """Waiver не снимает долг, а смягчает вердикт: пункт остаётся в выводе."""
    ids = [item["id"] for items in found.values() for item in items]
    waived = [{"id": item_id, "reason": waivers[item_id]} for item_id in dict.fromkeys(ids) if item_id in waivers]
    result = "pass" if not ids else "concerns" if all(item_id in waivers for item_id in ids) else "fail"
    return {"verdict": result, "total": len(ids), "debt": found, "waived": waived}


def report(result):
    reasons = {waiver["id"]: waiver["reason"] for waiver in result["waived"]}
    lines = [f"Вердикт: {result['verdict']}, долг {result['total']}, под waiver {len(reasons)}"]
    for category, items in result["debt"].items():
        if items:
            lines.append(f"{CATEGORIES[category]} ({len(items)}):")
            for item in items:
                text = ", ".join(part for part in (item.get("status") if category == "survived" else "", triage.class_text(item),
                                                   "проверка не прошла" if item.get("verify") == "failed" else "", item["title"]) if part)
                waiver = f" — waiver: {reasons[item['id']]}" if item["id"] in reasons else ""
                lines.append(f"  {item['id']}  {text}{waiver}")
    if result.get("triaged"):
        lines.append(f"Выжившие мутации с классом, не долг ({len(result['triaged'])}):")
        lines += [f"  {item['id']}  {item['status']}, {triage.class_text(item)}, {item['title']}" for item in result["triaged"]]
    if result.get("verified"):
        lines.append(f"Проверки допущений ({len(result['verified'])}):")
        lines += [f"  {check['id']}  {'ok' if check['ok'] else 'не прошла: ' + check['tail'].splitlines()[0]}" for check in result["verified"]]
    return "\n".join(lines)


def assess(spec_dir, args):
    checks = verify(load_spec(spec_dir), verify_dir(spec_dir)) if args.verify else None
    failed = {check["id"] for check in checks or [] if not check["ok"]}
    result = verdict(debt(spec_dir, args.compare, args.mutations, failed), load_waivers(spec_dir / WAIVERS_FILE))
    if checks is not None:
        result["verified"] = checks
    if args.mutations:
        result["triaged"] = triaged(args.mutations)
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
        result = dict(ABANDONED) if mark else assess(spec_dir, args)
    except (OSError, ValueError, yaml.YAMLError) as error:
        print(f"gate: {error}", file=sys.stderr)
        return 2
    text = json.dumps(result, ensure_ascii=False, indent=1)
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(text + "\n")
    print(text if args.json else f"{approvals.abandoned_text(mark)} — долга нет\n{report(result)}" if mark else report(result))
    failing = ("fail", "concerns") if args.fail_on == "concerns" else ("fail",)
    return 1 if result["verdict"] in failing else 0


if __name__ == "__main__":
    sys.exit(main())
