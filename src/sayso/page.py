import argparse
from datetime import datetime, timezone
import html
import json
from pathlib import Path
import re
import subprocess
import sys

from sayso import approvals, config, freshness, rounds, validate, weakening

HUNK = re.compile(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
CODE_REF = re.compile(r"^(.+?)(?::(\d+)(?:-(\d+))?)?$")
WEAK_EVIDENCE = {"none", "assumption"}
WEAKENING_RANK = 10
EXCERPT_BEFORE, EXCERPT_AFTER, EXCERPT_MAX = 6, 12, 40
CAUSE_REF = re.compile(r"((?:[\w.-]+/)+[\w.-]+\.\w+)(?::(\d+))?(?:\s+([A-Za-z_]\w*))?")


def git(root, *args):
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True).stdout


def parse_hunks(diff_text):
    hunks, current, body = {}, None, None
    for line in diff_text.split("\n"):
        if line.startswith("diff --git"):
            current, body = None, None
        elif line.startswith("+++ "):
            current = line[6:] if line.startswith("+++ b/") else None
        elif line.startswith("@@") and current:
            match = HUNK.match(line)
            start, count = int(match.group(1)), int(match.group(2) or 1)
            body = [line]
            hunks.setdefault(current, []).append({"start": start, "end": start + max(count, 1) - 1, "lines": body})
        elif body is not None:
            body.append(line)
    return {path: [{**h, "text": "\n".join(h.pop("lines"))} for h in items] for path, items in hunks.items()}


def added_lines(hunks):
    added = {}
    for path, items in hunks.items():
        numbers = added.setdefault(path, set())
        for hunk in items:
            number = hunk["start"]
            for line in hunk["text"].split("\n")[1:]:
                if line.startswith("+"):
                    numbers.add(number)
                    number += 1
                elif not line.startswith("-"):
                    number += 1
    return added


def module_of(path, module_dirs=()):
    parts = path.split("/")
    if parts[0] in module_dirs and len(parts) > 1:
        return parts[1]
    return parts[0]


def excerpt(ref, read_file, added):
    match = CODE_REF.match(ref)
    path = match.group(1)
    source = read_file(path)
    if source is None:
        return {"ref": ref, "path": path, "lines": [], "missing": True}
    lines = source.split("\n")
    marked = added.get(path, set())
    if not match.group(2):
        return {"ref": ref, "path": path, "focus": [0, 0], "whole": True,
                "lines": [[n, lines[n - 1], n in marked] for n in range(1, min(len(lines), EXCERPT_MAX) + 1)]}
    first = int(match.group(2))
    last = int(match.group(3) or first)
    start = max(1, first - EXCERPT_BEFORE)
    end = min(len(lines), max(last, first) + EXCERPT_AFTER, start + EXCERPT_MAX - 1)
    return {"ref": ref, "path": path, "focus": [first, last],
            "lines": [[n, lines[n - 1], n in marked] for n in range(start, end + 1)]}


def cause_refs(cause, read_file):
    """Ссылки на код из `cause` развилки: `путь:строка`, а без строки — определение идентификатора после пути,
    иначе его первое вхождение. Путь без строки и идентификатора и файлы, которых нет в коммите, пропускаются."""
    refs = []
    for path, line, ident in CAUSE_REF.findall(cause or ""):
        source = read_file(path)
        if source is None:
            continue
        if line:
            refs.append(f"{path}:{line}")
            continue
        if not ident:
            continue
        lines = source.split("\n")
        definition = re.compile(rf"\b(?:def|val|var|class|object|trait)\s+{ident}\b")
        used = re.compile(rf"\b{ident}\b")
        found = next((n for n, text in enumerate(lines, 1) if definition.search(text)), None) or \
            next((n for n, text in enumerate(lines, 1) if used.search(text)), None)
        if found:
            refs.append(f"{path}:{found}")
    return list(dict.fromkeys(refs))


def claim_rank(claim, mutation, draft=False):
    if draft:
        return {"high": 1, "medium": 3}.get(claim.get("risk"), 6)
    if mutation and mutation.get("status") == "survived":
        return 0
    weak = claim.get("evidence", {}).get("level") in WEAK_EVIDENCE
    table = {("high", True): 1, ("medium", True): 3, ("high", False): 4,
             ("medium", False): 6, ("low", True): 6, ("low", False): 8}
    return table.get((claim.get("risk"), weak), 6)


def assumption_rank(assumption):
    outcome = assumption.get("verification_outcome") or approvals.assumption_outcome(assumption)
    if outcome == "contradicted":
        return 0
    if outcome in ("confirmed", "accepted_risk", "rejected"):
        return 8
    return {"high": 1, "medium": 3}.get(assumption.get("severity"), 6)


def mutation_rank(mutation):
    return {"survived": 0, "killed": 9}.get(mutation.get("status"), 6)


def flows_by_code(code, step_files):
    return sorted({flow for ref in code for flow in step_files.get(CODE_REF.match(ref).group(1), [])})


def modules_by_code(code, module_dirs=()):
    return sorted({module_of(CODE_REF.match(ref).group(1), module_dirs) for ref in code})


def annotate_decisions(decisions, items, step_files, module_dirs=()):
    flows_by_item = {item["id"]: item["flows"] for item in items}
    for decision in decisions:
        linked = [*decision.get("claims", []), *decision.get("assumptions", [])]
        flows = sorted({flow for item_id in linked for flow in flows_by_item.get(item_id, [])})
        decision["flows"] = flows or flows_by_code(decision.get("code", []), step_files)
        decision["modules"] = modules_by_code(decision.get("code", []), module_dirs)
    return decisions


def build_items(claims, assumptions, mutations, step_files, module_dirs=(), draft=False, weakened=()):
    mutation_by_claim = {}
    unlinked = []
    for mutation in mutations:
        linked = mutation.get("claims") or []
        for claim_id in linked:
            mutation_by_claim.setdefault(claim_id, mutation)
        if not linked:
            unlinked.append(mutation)

    items = []
    for claim in claims:
        mutation = mutation_by_claim.get(claim["id"])
        items.append({"id": claim["id"], "kind": "claim", "title": claim.get("title"), "text": claim["claim"], "rank": claim_rank(claim, mutation, draft),
                      "flows": [claim["flow"]] if claim.get("flow") else flows_by_code(claim.get("code", []), step_files),
                      "code": claim.get("code", []), "claim": claim, "mutation": mutation})
    for assumption in assumptions:
        if "verification_outcome" not in assumption:
            assumption = {**assumption, "verification_outcome": approvals.assumption_outcome(assumption)}
        items.append({"id": assumption["id"], "kind": "assumption", "title": assumption.get("title"), "text": assumption["assumption"],
                      "rank": assumption_rank(assumption), "flows": flows_by_code(assumption.get("code", []), step_files),
                      "code": assumption.get("code", []), "assumption": assumption})
    for mutation in unlinked:
        code = [mutation["file"]]
        items.append({"id": mutation["id"], "kind": "mutation", "title": None, "text": mutation["claim"], "rank": mutation_rank(mutation),
                      "flows": flows_by_code(code, step_files), "code": code, "mutation": mutation})
    for number, entry in enumerate(weakened, 1):
        if not weakening.is_open(entry):
            continue
        code = [] if any(finding["kind"] == "removed-file" for finding in entry["findings"]) else [entry["file"]]
        items.append({"id": f"w{number}", "kind": "weakening", "title": f"Ослаблены тесты: {Path(entry['file']).name}",
                      "text": entry["file"], "rank": WEAKENING_RANK, "flows": flows_by_code(code, step_files), "code": code,
                      "weakening": {"file": entry["file"], "lines": weakening.item_lines(entry), "explained": weakening.explained_lines(entry)}})
    block = weakening.explained_block(weakened)
    if block:
        items.append({"id": "w-auto", "kind": "weakening", "title": f"Объяснено автоматически: {len(block)}",
                      "text": "Находки, объяснённые переименованием, переносом, спекой задачи или судьёй", "rank": WEAKENING_RANK,
                      "flows": [], "code": [], "readonly": True, "weakening": {"file": "", "lines": [], "explained": block}})
    for item in items:
        item["modules"] = modules_by_code(item["code"], module_dirs)
    items.sort(key=lambda item: (item["rank"], item["kind"] != "assumption", item["id"]))
    return items


def order_modules(items, order=()):
    present = {module for item in items for module in item["modules"]}
    known = [module for module in order if module in present]
    return known + sorted(present - set(known))


def main(argv=None, prog=None):
    parser = argparse.ArgumentParser(prog=prog, description="Собирает страницу разбора изменения из результатов review-pack")
    parser.add_argument("--inputs", required=True,
                        help="каталог с tour.json, claims.json, assumptions.json, decisions.json, mutations.json")
    parser.add_argument("--base", default="origin/master", help="ревизия, от общего предка с которой строится diff")
    parser.add_argument("--head", default="HEAD", help="проверяемая ревизия")
    parser.add_argument("--title", required=True, help="название страницы, например «Разбор PR #1740»")
    parser.add_argument("--subtitle", default="", help="подзаголовок: задача и тема")
    parser.add_argument("--branch", default="", help="ветка проверяемого кода; по умолчанию текущая, если проверяется HEAD")
    parser.add_argument("--browse-url", help="префикс ссылок на файлы в репозитории; по умолчанию browse_url из конфига")
    parser.add_argument("--out", required=True, help="куда записать HTML")
    parser.add_argument("--draft", action="store_true", help="пакет из черновика спеки: без diff и базы")
    parser.add_argument("--weakening", help="weakening.json от sayso weakening: группа «Что ослабло» после мутаций")
    parser.add_argument("--force", action="store_true", help="собрать страницу, даже если проверка пакета нашла ошибки")
    config.add_argument(parser)
    args = parser.parse_args(argv)
    root = config.repo_root()
    settings = config.load(args.config, root)
    inputs = Path(args.inputs)
    pin = validate.pin_meta(inputs) is not None
    task_meta = approvals.task_meta(inputs)
    task = task_meta is not None
    manifest = rounds.read_complete_json(inputs / freshness.MANIFEST) if task else None
    head = git(root, "rev-parse", args.head).strip()
    hunks = {} if args.draft or pin or task else parse_hunks(git(root, "diff", git(root, "merge-base", args.base, head).strip(), head))
    added = added_lines(hunks)
    sources = {}

    def read_file(path):
        if path not in sources:
            try:
                sources[path] = git(root, "show", f"{head}:{path}")
            except subprocess.CalledProcessError:
                sources[path] = None
        return sources[path]

    report = validate.validate(root, inputs, args.base, head, validate.test_path(settings), args.draft)
    if task:
        check_path = inputs / "page-check.json"
        rounds.write_json(check_path, {"head": head, **report.found})
        for error in report.errors:
            print(error)
        print(f"Проверка страницы: ошибок {len(report.errors)}, предупреждений {len(report.warnings)} — {check_path}")
    else:
        print(report.text())
    if report.errors and not args.force:
        print("Страница не собрана: исправь пакет или запусти с --force, понимая, что карточки могут врать")
        return 1
    tour = validate.read_tour(inputs / "tour.json")[1] or {"flows": [], "mechanical": []}
    step_files = {}
    for flow in tour.get("flows", []):
        for ref in validate.flow_files(flow):
            step_files.setdefault(ref.split(":", 1)[0], set()).add(flow["id"])
    step_files = {path: sorted(flows) for path, flows in step_files.items()}
    def items_of(name):
        return validate.read_items(inputs / name)[1] or []

    items = build_items(items_of("claims.json"), items_of("assumptions.json"), items_of("mutations.json"), step_files,
                        settings["module_dirs"], args.draft or pin or task, weakening.load(args.weakening) if args.weakening else ())
    decisions = annotate_decisions(items_of("decisions.json"), items, step_files, settings["module_dirs"])
    for source in [*(entry.get("claim") or entry.get("assumption") or {} for entry in items), *decisions]:
        if source.get("hash"):
            source["verdict_hash"] = approvals.verdict_hash(source)
    for entry in [*items, *decisions]:
        tests = ((entry.get("claim") or {}).get("pin") or {}).get("tests")
        code = entry.get("code") or cause_refs(entry.get("cause"), read_file)
        entry["excerpts"] = ([test["excerpt"] for test in tests if test.get("excerpt")] if tests is not None
                             else [excerpt(ref, read_file, added) for ref in code])
    data = {
        "title": args.title,
        "subtitle": args.subtitle,
        "head": head,
        "browseUrl": args.browse_url if args.browse_url is not None else settings["browse_url"],
        "storageKey": f"review:{head[:12]}",
        "inputs": args.inputs,
        "flows": [{"id": flow["id"], "title": flow["title"]} for flow in tour.get("flows", [])],
        "items": items,
        "decisions": decisions,
        "modules": order_modules(items, settings["module_order"]),
        "draft": args.draft,
        "pin": pin,
        "task": task,
        "decided": (rounds.read_complete_json(inputs / "decided.json") or {}) if task else {},
        "product": (rounds.read_complete_json(inputs / approvals.PRODUCT_PACK) or {}).get("items", []) if task else [],
        "taskLock": {key: task_meta.get(key) for key in ("tests_locked", "open_forks", "open_reworks")} if task else None,
        "scope": rounds.pack_scope(inputs) if args.draft or task else None,
    }
    templates = Path(__file__).parent / "templates"
    page = ((templates / "page_template.html").read_text()
            .replace("__TITLE__", html.escape(args.title))
            .replace("/*__STATE__*/", (templates / "page_state.js").read_text()))
    Path(args.out).write_text(page)
    data["built_at"] = datetime.now(timezone.utc).isoformat()
    (Path(args.out).parent / "data.json").write_text(json.dumps(data, ensure_ascii=False))
    branch = args.branch or (git(root, "rev-parse", "--abbrev-ref", "HEAD").strip() if git(root, "rev-parse", "HEAD").strip() == head else "")
    reviewable = len(items) + sum(1 for decision in decisions if decision.get("source") != "owner")
    if task:
        reviewable = sum(1 for entry in [*items, *decisions] if (entry.get("claim") or entry.get("assumption") or entry).get("queue"))
    summary = {"title": args.title, "subtitle": args.subtitle, "head": head, "branch": branch, "total": reviewable, "draft": args.draft, "pin": pin,
               **({"task": True} if task else {})}
    (Path(args.out).parent / "pack.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1))
    built_revision = (manifest or {}).get("repositories", {}).get("primary", {}).get("revision")
    if not report.errors and built_revision == head:
        freshness.publish_page(inputs, manifest, Path(args.out))
    print(f"Страница: {args.out} ({(Path(args.out).parent / 'data.json').stat().st_size // 1024} КБ данных, коммит {head[:9]})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
