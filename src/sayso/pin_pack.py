import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys

import yaml

from sayso import adapters, approvals, config, draft_pack, rounds

TEST_KEYS = ("module", "suite", "name")
CHECK_MARKERS = ("mustBe", "must ", "shouldBe", "assert", "verify", "mustEqual", ".loneElement", "mustBe empty")


def test_key(test):
    return {key: str(test.get(key) or "") for key in TEST_KEYS}


def body_hash(lines):
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()[:approvals.HASH_LENGTH]


def load_journal(path):
    return yaml.safe_load(Path(path).read_text()) or []


def task_journal(spec, path):
    if path:
        return load_journal(path)
    primary = (spec["change"].get("repos") or ["primary"])[0]
    records = []
    for scenario in spec["scenario"]:
        tests = []
        for test in scenario.get("tests") or []:
            if not isinstance(test, dict) or not test.get("suite") or not test.get("name"):
                continue
            repo, module = test.get("repo"), test.get("module") or ""
            if repo and repo not in (primary, "primary") and not module.startswith(f"{repo}/"):
                module = f"{repo}/{module}"
            tests.append({**test, "module": module})
        if tests:
            records.append({"scenario": scenario["id"], "tests": tests})
    return records


def line_kinds(lines):
    """Строки тела теста: `check` — проверка, `setup` — подготовка до первой проверки, остальное пусто."""
    checks = [any(marker in line for marker in CHECK_MARKERS) for line in lines]
    first = checks.index(True) if True in checks else 0
    return ["check" if check else "setup" if number < first else "" for number, check in enumerate(checks)]


def pinned_test(test, source):
    if source is None:
        return {**test_key(test), "found": False}
    first, last = source["line"], source["line"] + len(source["lines"]) - 1
    return {**test_key(test), "found": True, "file": source["file"], "line": first, "end": last,
            "truncated": source["truncated"],
            **({} if source["truncated"] else {"body_hash": body_hash(source["lines"])}),
            "excerpt": {"ref": f"{source['file']}:{first}-{last}", "path": source["file"], "focus": [first, first],
                        "lines": [[first + n, text, False] for n, text in enumerate(source["lines"])], "kinds": line_kinds(source["lines"])}}


def merge_journal(journal):
    """Записи одного сценария из разных частей журнала — одна: тесты и коммиты без повторов, красные прогоны и мутации все."""
    merged = {}
    for entry in journal:
        record = merged.setdefault(entry.get("scenario"), {"scenario": entry.get("scenario"), "tests": [], "reds": [], "green": True,
                                                          "commits": [], "mutations": [], "notes": []})
        known = [test_key(test) for test in record["tests"]]
        record["tests"] += [test for test in entry.get("tests") or [] if test_key(test) not in known]
        record["reds"] += [entry["red"]] if entry.get("red") else []
        record["green"] = record["green"] and bool(entry.get("green"))
        record["commits"] += [str(commit) for commit in entry.get("commits") or [] if str(commit) not in record["commits"]]
        record["mutations"] += [entry["mutation"]] if entry.get("mutation") else []
        record["notes"] += [approvals.flat(entry["note"])] if entry.get("note") else []
    return list(merged.values())


def pin_claim(scenario, flow, tests, pin):
    return {
        "id": scenario["id"], "title": scenario.get("title"), "flow": flow,
        "claim": f"Дано {approvals.flat(scenario.get('given'))} / Когда {approvals.flat(scenario.get('when'))} / Тогда {approvals.flat(scenario.get('then'))}",
        **{key: approvals.flat(scenario.get(key)) for key in ("given", "when", "then")},
        "code": [test["excerpt"]["ref"] for test in tests if test["found"] and not test.get("repo")],
        "evidence": {"level": "unit-test", "refs": [f"{test['suite']}: {test['name']}" for test in tests]},
        "risk": scenario.get("risk"), "assumptions": [], "pin": {"tests": tests, **pin}, **draft_pack.summary_of(scenario),
        "hash": approvals.item_hash("scenario", scenario)}


def convert(spec, journal, locate, head):
    """Пункт консоли на запись журнала: сценарий из спеки, тела его тестов из рабочего дерева, красный прогон и мутация."""
    scenarios = {item["id"]: item for item in spec["scenario"]}
    entries = [entry for entry in journal if entry.get("scenario") in scenarios]
    flow_by_scenario, flows = draft_pack.flows_of([scenarios[entry["scenario"]] for entry in entries], spec.get("groups", {}),
                                                  (spec["change"].get("repos") or ["online"])[0])
    claims = []
    for entry in entries:
        scenario = scenarios[entry["scenario"]]
        tests = [pinned_test(test, locate(test)) for test in entry.get("tests") or []]
        claims.append(pin_claim(scenario, flow_by_scenario[scenario["id"]], tests,
                                {"red": entry.get("red") or {}, "green": entry.get("green"),
                                 "commits": [str(commit) for commit in entry.get("commits") or []], "mutation": entry.get("mutation")}))
    for flow in flows:
        flow["files"] = draft_pack.unique(ref for claim in claims if claim["flow"] == flow["id"] for ref in claim["code"])
    unknown = [str(entry.get("scenario")) for entry in journal if entry.get("scenario") not in scenarios]
    return {"tour.json": {"head": head, "flows": flows, "mechanical": [], "uncovered": []},
            "claims.json": {"head": head, "items": claims}}, unknown


def main(argv=None, prog=None):
    parser = argparse.ArgumentParser(prog=prog, description="Журнал исполнителя в пакет консоли: владелец подтверждает, что тест про сценарий")
    parser.add_argument("--spec", required=True, help="каталог спеки изменения spec/changes/KO-<n>")
    parser.add_argument("--journal", required=True, help="журнал исполнителя journal.yaml")
    parser.add_argument("--repo", required=True, help="worktree с тестами")
    parser.add_argument("--out", required=True, help="каталог пакета")
    parser.add_argument("--head", required=True, help="коммит worktree, по которому собран пакет")
    parser.add_argument("--title", required=True, help="название страницы")
    parser.add_argument("--subtitle", default="", help="подзаголовок")
    config.add_argument(parser)
    args = parser.parse_args(argv)
    root = config.repo_root(args.repo)
    try:
        adapter = adapters.load(config.load(args.config, root)["test_index"])
    except (ValueError, FileNotFoundError) as error:
        print(error, file=sys.stderr)
        return 1
    head = subprocess.run(["git", "rev-parse", args.head], cwd=root, capture_output=True, text=True, check=True).stdout.strip()
    spec = approvals.load_draft(args.spec)
    spec["groups"] = draft_pack.section_groups(Path(args.spec) / "scenarios.yaml")
    files, unknown = convert(spec, load_journal(args.journal),
                             lambda test: adapter.test_source(root, *(str(test.get(key) or "") for key in TEST_KEYS)), head)
    out = Path(args.out)
    for name, data in files.items():
        rounds.write_json(out / name, data)
    rounds.write_json(out / "pin.json", {"head": head, "spec": str(Path(args.spec).resolve()), "journal": str(Path(args.journal).resolve())})
    claims = files["claims.json"]["items"]
    summary = {"title": args.title, "subtitle": args.subtitle, "head": head, "branch": "", "total": len(claims), "draft": False, "pin": True}
    (out / "pack.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1))
    for scenario_id in unknown:
        print(f"Пропущено: {scenario_id}: такого сценария в спеке нет")
    missing = [f"{claim['id']}: {test['suite']} «{test['name']}»" for claim in claims for test in claim["pin"]["tests"] if not test["found"]]
    for line in missing:
        print(f"Тест не найден в worktree: {line}")
    high = sum(1 for claim in claims if claim.get("risk") == "high")
    print(f"Пакет {out}: сценариев {len(claims)}, из них high {high}, тестов не найдено {len(missing)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
