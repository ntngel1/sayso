import argparse
import json
from pathlib import Path
import re
import sys

import yaml

FIELDS = ("file", "old", "new", "module", "tests")
CONDITION = re.compile(r"^(\s*)if \((.+)\) \{(\s*)$")
CONSTANT = re.compile(r"^\s*if \((?:true|false)\) \{\s*$")


def load_journal(path):
    return yaml.safe_load(Path(path).read_text()) or []


def matches_commits(entry, commits):
    return any(str(own).startswith(wanted) or wanted.startswith(str(own))
               for own in entry.get("commits") or [] for wanted in commits)


def suite_names(tests):
    return [str(test).split(":", 1)[0].strip() for test in tests]


def rewrite_constant(mutation):
    condition = CONDITION.match(mutation["old"])
    if not condition or not CONSTANT.match(mutation["new"]):
        return mutation
    indent, expression, tail = condition.groups()
    return {**mutation, "new": f"{indent}if (!({expression})) {{{tail}", "rewritten": "constant condition"}


def merge(entries):
    merged = {}
    for entry in entries:
        mutation = rewrite_constant(entry["mutation"])
        key = (mutation["file"], mutation["old"], mutation["new"])
        target = merged.setdefault(key, {**{field: mutation[field] for field in FIELDS if field != "tests"},
                                         "claims": [], "tests": [],
                                         **({"rewritten": mutation["rewritten"]} if "rewritten" in mutation else {})})
        if mutation.get("from") and "from" not in target:
            target["from"] = mutation["from"]
        scenario = str(entry.get("scenario"))
        if scenario not in target["claims"]:
            target["claims"].append(scenario)
        for suite in suite_names(mutation["tests"]):
            if suite not in target["tests"]:
                target["tests"].append(suite)
    return list(merged.values())


def invalid_reason(repo, mutation):
    target = Path(repo) / mutation["file"]
    count = target.read_text(errors="replace").count(mutation["old"]) if target.is_file() else 0
    if count == 0:
        return "old not found"
    if count > 1:
        return f"old ambiguous ({count})"
    return None


def build(journal, commits=None, repo=None):
    entries = [entry for entry in journal if isinstance(entry, dict) and entry.get("mutation")]
    if commits:
        entries = [entry for entry in entries if matches_commits(entry, commits)]
    invalid, complete = [], []
    for entry in entries:
        missing = [field for field in FIELDS if not entry["mutation"].get(field)]
        if missing:
            invalid.append({"claims": [str(entry.get("scenario"))], **entry["mutation"], "invalid": f"нет полей {missing}"})
        else:
            complete.append(entry)
    plan = []
    for mutation in merge(complete):
        reason = invalid_reason(repo, mutation) if repo else None
        if reason:
            invalid.append({**mutation, "invalid": reason})
        else:
            plan.append({"id": f"m{len(plan) + 1}", "claim": f"Сценарии {', '.join(mutation['claims'])}", **mutation})
    return plan, invalid


def main(argv=None, prog=None):
    parser = argparse.ArgumentParser(prog=prog, description="План мутаций из журнала исполнителя")
    parser.add_argument("--journal", required=True, help="журнал исполнителя journal.yaml")
    parser.add_argument("--out", required=True, help="куда записать план мутаций JSON")
    parser.add_argument("--commits", help="через запятую: только записи с этими коммитами (по префиксу sha)")
    parser.add_argument("--repo", help="worktree реализации: old должен встречаться в файле ровно один раз")
    args = parser.parse_args(argv)
    commits = [sha.strip() for sha in (args.commits or "").split(",") if sha.strip()]
    plan, invalid = build(load_journal(args.journal), commits, args.repo)
    Path(args.out).write_text(json.dumps(plan, ensure_ascii=False, indent=1) + "\n")
    rewritten = sum(1 for mutation in plan if "rewritten" in mutation)
    print(f"Мутаций в плане: {len(plan)}, условие переписано: {rewritten}. План: {args.out}")
    if invalid:
        print(f"Не попали в план: {len(invalid)}")
        for mutation in invalid:
            print(f"  {', '.join(mutation['claims'])}: {mutation['invalid']} — {mutation.get('file')}: {mutation.get('old')}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
