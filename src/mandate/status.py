import argparse
import json
from pathlib import Path
import subprocess
import sys

import yaml

from mandate import approvals, files, gate, pins, rebuild, rounds, serve, task_pack, validate, weakening

MAX_IDS = 8


def ids_text(ids):
    more = f" и ещё {len(ids) - MAX_IDS}" if len(ids) > MAX_IDS else ""
    return ", ".join(ids[:MAX_IDS]) + more


def spec_facts(draft, signed, states):
    scenarios, decisions = draft["scenario"], draft["decision"]
    return {
        "scenarios": {"total": len(scenarios),
                      "signed": sum(1 for item in scenarios if approvals.current_signature(signed, "scenario", item)),
                      "unsigned": len(gate.unsigned(draft, signed, states)),
                      "guard": sum(1 for item in scenarios if item.get("kind") == "guard")},
        "decisions": {"total": len(decisions),
                      "signed": sum(1 for item in decisions if approvals.current_signature(signed, "decision", item)),
                      "open": len(gate.forks(draft, signed))},
        "assumptions": {"total": len(draft["assumption"]), "high_unconfirmed": len(gate.assumptions_high(draft, signed))},
    }


def open_forks(draft, signed):
    found = {item["id"] for item in gate.forks(draft, signed)}
    return [{"id": item["id"], "title": approvals.flat(item.get("title")), "raised": item.get("raised"),
             "blocking": bool(item.get("blocking")), "implemented": item.get("implemented")}
            for item in draft["decision"] if item.get("id") in found]


def provisional(draft, signed, spec_dir):
    records = {record.get("id"): record for record in gate.read_list(spec_dir / approvals.PRODUCT_FILE)}
    return [{**item, "status": records.get(item["id"], {}).get("status", "open")} for item in gate.provisional(draft, signed)]


def pin_facts(draft, signed, states, pinned):
    """High-сценарии с действующей подписью «верно» — те же, чьи тесты считает долгом `gate`; `judged` — подписанные по судье."""
    high = [scenario["id"] for scenario in draft["scenario"]
            if scenario.get("risk") == "high" and scenario.get("kind") != "guard" and states.get(scenario["id"], ("",))[0] != "dropped"
            and (approvals.current_signature(signed, "scenario", scenario) or {}).get("verdict") == "approved"]
    approved = [entry for entry in pinned if entry.get("verdict") == "approved"]
    current = {entry.get("scenario") for entry in approved if not entry.get("stale")}
    stale = [item for item in high if item not in current and any(entry.get("scenario") == item for entry in approved)]
    missing = [item for item in high if item not in current and item not in stale]
    judged = {entry.get("scenario") for entry in approved if entry.get("judge") and not entry.get("stale")}
    return {"signed": len(high) - len(stale) - len(missing), "stale": len(stale), "missing": len(missing),
            "judged": sum(1 for item in high if item in judged), "stale_ids": stale, "missing_ids": missing}


def pack_facts(pack, saved, abandoned=False):
    """У брошенного изменения «отстал» и устаревшие пункты не считаются: Stop-хук не должен требовать пересборки."""
    meta = rounds.read_complete_json(pack / "pack.json") or {}
    head = meta.get("head") or ""
    repo = saved.get("repo") or ""
    worktree_head = subprocess.run(["git", "-C", repo, "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    facts = {"path": str(pack), "repo": repo, "head": head, "worktree_head": worktree_head,
             "behind": not abandoned and bool(head) and not worktree_head.startswith(head),
             "stale_items": [item["id"] for item in validate.stale_items(repo, pack, head)] if head and not abandoned else [],
             "open_rounds": [item["round"] for item in rounds.open_rounds(pack)],
             "unread_answers": serve.pack_summary(pack.name, pack)["answers"]}
    if saved.get("mutations"):
        facts["mutations"] = saved["mutations"]
    if saved.get("weakening") and Path(saved["weakening"]).exists():
        facts["weakening"] = len(weakening.load(saved["weakening"]))
    return facts


def outside_touches(change, saved):
    """Сбой подсчёта не роняет status: Stop-хук пропустил бы пакет целиком вместе с проверкой «отстал»."""
    if not saved.get("repo"):
        return {}
    if not change.get("base"):
        return {"outside_touches_error": "в change.yaml нет base"}
    try:
        return {"outside_touches": [item["name"] for item in files.touched(saved["repo"], change, change["base"]) if not item["in_touches"]]}
    except (OSError, ValueError, yaml.YAMLError, subprocess.CalledProcessError) as error:
        return {"outside_touches_error": (getattr(error, "stderr", None) or str(error)).strip()}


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
    return "ready" if facts["gate"]["verdict"] == "pass" else "verify"


def next_step(facts):
    pack = facts.get("pack") or {}
    blocking = [fork["id"] for fork in facts["forks"] if fork["blocking"]]
    unpinned = facts["pins"]["missing_ids"] + facts["pins"]["stale_ids"]
    if facts.get("abandoned"):
        return "удали папку изменения или сними abandoned"
    if pack.get("behind"):
        return f"пересобери: `mandate rebuild {pack['path']}`"
    if pack.get("stale_items"):
        return f"перепроверь пункты {ids_text(pack['stale_items'])} и пересобери: `mandate rebuild {pack['path']}`"
    if pack.get("open_rounds"):
        return f"разбери пачку: `mandate rounds pending --inputs {pack['path']} --by <сессия>`"
    if facts.get("outside_touches"):
        return f"задета capability {ids_text(facts['outside_touches'])} вне touches: открой развилку или добавь в touches"
    if blocking:
        return f"ждёт владельца: {ids_text(blocking)}"
    if facts["reworks"]:
        return f"переделка по {', '.join(facts['reworks'])}, затем `mandate task-pack … --rework-done {','.join(facts['reworks'])}`"
    if unpinned:
        return f"подпись тестов: {ids_text(unpinned)}"
    if facts["gate"]["verdict"] != "pass":
        return f"долг: {facts['gate']['total']}, см. `mandate gate --spec {facts['spec']}`"
    return "готово к `mandate archive`"


def status(spec_dir, pack=None, saved=None):
    saved = saved or {}
    draft = gate.load_spec(spec_dir)
    signed = {entry.get("id"): entry for entry in gate.read_list(spec_dir / "approvals.yaml")}
    states = task_pack.branch_states(draft, signed, task_pack.exclusive_pairs(draft["scenario"]))
    pinned = gate.read_list(spec_dir / pins.PINS_FILE)
    rework_done = {item.strip() for item in (saved.get("rework_done") or "").split(",") if item.strip()}
    lock = task_pack.test_lock(draft, signed, rework_done)
    mark = approvals.abandoned(draft["change"])
    result = gate.ABANDONED if mark else gate.verdict(gate.debt(spec_dir, mutations=saved.get("mutations") or None),
                                                      gate.load_waivers(spec_dir / gate.WAIVERS_FILE))
    facts = {"spec": str(spec_dir), "task": draft["change"].get("task") or spec_dir.name, "mode": draft["change"].get("mode") or "full",
             **({"abandoned": mark} if mark else {}),
             "counts": spec_facts(draft, signed, states), "forks": open_forks(draft, signed),
             "reworks": lock["open_reworks"], "tests_locked": lock["tests_locked"],
             "provisional": provisional(draft, signed, spec_dir), "pins": pin_facts(draft, signed, states, pinned),
             **({"pack": pack_facts(pack, saved, bool(mark))} if pack else {}),
             "gate": {"verdict": result["verdict"], "total": result["total"], "debt": result["debt"]}}
    facts.update(outside_touches(draft["change"], saved))
    implementing = (spec_dir / pins.PINS_FILE).exists() or bool(saved.get("journal") and Path(saved["journal"]).exists())
    return {**facts, "phase": phase(facts, signed, implementing), "next": next_step(facts)}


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
        if pack["open_rounds"]:
            lines.append(f"Пачки без ответа: {', '.join(map(str, pack['open_rounds']))}")
        if pack["unread_answers"]:
            lines.append(f"Ответов, не открытых владельцем: {pack['unread_answers']}")
        if pack.get("weakening"):
            lines.append(f"Ослаблены тесты в файлах: {pack['weakening']}")
    if facts.get("outside_touches"):
        lines.append(f"Задеты capability вне touches: {', '.join(facts['outside_touches'])}")
    if facts.get("outside_touches_error"):
        lines.append(f"Задетые capability не посчитаны: {facts['outside_touches_error']}")
    lines.append(f"Долг: {facts['gate']['total']} ({facts['gate']['verdict']})")
    lines.append(f"Дальше: {facts['next']}")
    return "\n".join(lines)


def main(argv=None, prog=None):
    parser = argparse.ArgumentParser(prog=prog, description="Состояние задачи по спеке и пакету: фаза, что ждёт владельца и исполнителя, что дальше")
    parser.add_argument("--spec", help="каталог спеки изменения spec/changes/KO-<n>; по умолчанию — из pack.yaml пакета")
    parser.add_argument("--pack", help="каталог пакета задачи с pack.yaml")
    parser.add_argument("--json", action="store_true", help="факты JSON в stdout вместо текста")
    args = parser.parse_args(argv)
    if not args.spec and not args.pack:
        parser.error("нужен --spec или --pack")
    try:
        pack = Path(args.pack).resolve() if args.pack else None
        saved = rebuild.load(pack) if pack else {}
        spec = args.spec or saved.get("spec")
        if not spec:
            raise ValueError(f"{pack / task_pack.PACK_ARGS}: нет spec")
        facts = status(Path(spec), pack, saved)
    except (OSError, ValueError, KeyError, yaml.YAMLError, subprocess.CalledProcessError) as error:
        print(f"status: {error}", file=sys.stderr)
        return 2
    print(json.dumps(facts, ensure_ascii=False, indent=1) if args.json else report(facts))
    return 0


if __name__ == "__main__":
    sys.exit(main())
