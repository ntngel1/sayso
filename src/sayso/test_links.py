import argparse
import json
from pathlib import Path
import subprocess
import sys

import yaml

from sayso import adapters, approvals, config, gate, pin_pack, pins, rebuild, task_pack, test_coverage


def repositories(saved, primary_adapter):
    locations = {"primary": (config.repo_root(saved["repo"]), None, adapters.load(primary_adapter))}
    for repo, (path, revision) in task_pack.repo_extras(saved.get("repo_extra")).items():
        root = config.repo_root(path)
        locations[repo] = (root, revision, adapters.load(config.test_index(root, primary_adapter, revision)))
    return locations


def plan(saved, wanted_scenarios, wanted_tests):
    if not saved.get("journal"):
        raise ValueError("в pack.yaml нет журнала исполнителя")
    folder = Path(saved["spec"])
    spec = gate.load_spec(folder)
    signed = {entry["id"]: entry for entry in gate.read_list(folder / "approvals.yaml")}
    active = test_coverage.applicable(spec, signed)
    root = config.repo_root(saved["repo"])
    locations = repositories(saved, config.load(saved.get("config") or None, root)["test_index"])
    aliases = test_coverage.aliases(spec, locations)
    primary = (spec["change"].get("repos") or ["primary"])[0]
    journal = pin_pack.load_journal(saved["journal"])
    recorded = {item["id"]: {test_coverage.reference(test, aliases) for test in item.get("tests") or []} for item in active.values()}
    result = {"add": [], "present": [], "skipped": []}
    seen, resolved = set(), {}
    for note in journal:
        scenario = note.get("scenario")
        if wanted_scenarios and scenario not in wanted_scenarios:
            continue
        for test in note.get("tests") or []:
            if wanted_tests and (not isinstance(test, dict) or test.get("name") not in wanted_tests):
                continue
            key = test_coverage.reference(test, aliases)
            identity = (scenario, key or repr(test))
            if identity in seen:
                continue
            seen.add(identity)
            row = {"scenario": scenario, "test": test}
            if scenario not in active or key is None:
                reason = "сценарий неприменим или отсутствует" if scenario not in active else "ссылка не определяет тест или его репозиторий"
                result["skipped"].append({**row, "reason": reason})
                continue
            if key in recorded[scenario]:
                result["present"].append(row)
                continue
            repo, module, suite, name = key
            if repo not in locations:
                result["skipped"].append({**row, "reason": f"не передан checkout репозитория {repo}"})
                continue
            root, revision, adapter = locations[repo]
            if key not in resolved:
                resolved[key] = adapter.test_source(root, module, suite, name, revision)
            source = resolved[key]
            if not source or source.get("truncated"):
                result["skipped"].append({**row, "reason": "тест не найден" if not source else "полное тело теста не определено"})
                continue
            result["add"].append({"scenario": scenario, "test": {"repo": primary if repo == "primary" else repo,
                                                                  "module": module, "suite": suite, "name": name},
                                  "file": source["file"], "line": source["line"]})
    return result


def main(argv=None, prog=None):
    parser = argparse.ArgumentParser(prog=prog, description="Перенос найденных ссылок журнала в tests сценариев, без подписей и доказательств")
    parser.add_argument("--pack", required=True, help="пакет с pack.yaml и путём к журналу")
    parser.add_argument("--scenario", action="append", help="взять только сценарий с указанным id; можно повторить")
    parser.add_argument("--test", action="append", help="взять только тест с указанным именем; можно повторить")
    parser.add_argument("--write", action="store_true", help="записать найденные ссылки в scenarios.yaml")
    parser.add_argument("--json", action="store_true", help="вывести план и причины пропусков в JSON")
    args = parser.parse_args(argv)
    try:
        saved = rebuild.load(args.pack)
        wanted_scenarios, wanted_tests = set(args.scenario or []), set(args.test or [])
        result = plan(saved, wanted_scenarios, wanted_tests)
        rows = [*result["add"], *result["present"], *result["skipped"]]
        missing_scenarios = wanted_scenarios - {row["scenario"] for row in rows}
        missing_tests = wanted_tests - {row["test"].get("name") for row in rows if isinstance(row["test"], dict)}
        if missing_scenarios or missing_tests:
            result["missing"] = {"scenarios": sorted(missing_scenarios), "tests": sorted(missing_tests)}
        incomplete = bool(missing_scenarios or missing_tests or ((wanted_scenarios or wanted_tests) and result["skipped"]))
        if args.write and not incomplete:
            tests = {}
            for row in result["add"]:
                tests.setdefault(row["scenario"], []).append(row["test"])
            result["written"] = pins.fill_tests(Path(saved["spec"]) / "scenarios.yaml", tests)
    except (AttributeError, KeyError, OSError, TypeError, ValueError, yaml.YAMLError, subprocess.CalledProcessError) as error:
        print(f"test-links: {error}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=1))
    else:
        print(f"Ссылки из журнала: новых {len(result['add'])}, уже в спеке {len(result['present'])}, пропущено {len(result['skipped'])}")
        for row in result["add"]:
            print(f"{row['scenario']}: {row['test']['repo']}:{row['file']}:{row['line']} — {row['test']['name']}")
        for row in result["skipped"]:
            print(f"{row['scenario']}: {row['test']} — {row['reason']}")
        if missing_scenarios or missing_tests:
            print(f"Не найдены в журнале: {', '.join(sorted(missing_scenarios | missing_tests))}")
        if args.write and incomplete:
            print("Ссылки не записаны: часть выбранных ссылок не определена")
        elif args.write:
            print(f"Сценариев обновлено: {len(result['written'])}")
    return int(incomplete)
