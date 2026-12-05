from collections import Counter, defaultdict
from pathlib import Path
import subprocess

import yaml

from sayso import adapters, approvals, config, files, freshness, pin_pack, weakening

REPORT = "test-coverage.json"


def applicable(spec, signed):
    current = spec["scenario"]
    states = approvals.branch_states(spec, signed, approvals.exclusive_pairs(current))
    active = {item["id"]: item for item in current
              if item["id"] not in states and not approvals.retired_of(item)
              and not item.get("superseded_by")
              and (approvals.current_signature(signed, "scenario", item) or {}).get("verdict") != "rejected"}
    replaced = {item.get("replaces") for item in active.values()}
    old = {key: item for key, item in (spec.get("capability_scenarios") or {}).items()
           if key not in replaced and not item.get("superseded_by") and not approvals.retired_of(item)}
    return {**old, **active}


def aliases(spec, repo_names):
    primary, *declared = spec["change"].get("repos") or ["primary"]
    return {**{name: name for name in [*repo_names, *declared]}, "primary": "primary", primary: "primary"}


def reference(test, names):
    if not isinstance(test, dict):
        return None
    module, suite, name = pin_pack.test_key(test).values()
    prefix, separator, rest = module.partition("/")
    scoped = bool(separator and prefix in names)
    repo = names.get(test.get("repo")) if test.get("repo") else names[prefix] if scoped else "primary"
    if repo and suite and name and (not scoped or names[prefix] == repo):
        return repo, rest if scoped else module, suite, name
    return None


def references(spec, signed, journal, repo_names):
    available = applicable(spec, signed)
    names = aliases(spec, repo_names)
    recorded, local = defaultdict(set), defaultdict(set)
    for records, result in ((available.values(), recorded), ((note for note in journal if note.get("scenario") in available), local)):
        for record in records:
            for test in record.get("tests") or []:
                resolved = reference(test, names)
                if resolved:
                    repo, *key = resolved
                    result[repo].add(tuple(key))
    return recorded, local


def compare(adapter, snapshot, reference):
    root = Path(snapshot["path"])
    revision = snapshot["revision"]
    worktree = snapshot.get("worktree", revision == snapshot["head"])
    revision_base = snapshot.get("comparison") or freshness.comparison(root, reference, revision)
    base = revision_base["base"]
    if not base:
        raise ValueError(revision_base["error"])
    changed = weakening.changed_tests(root, base, None if worktree else revision, adapter.TEST_PATH)
    if worktree:
        changed += [("A", path, path) for path in snapshot.get("untracked_tests", {}) if adapter.TEST_PATH.search(path)]
    candidates, unindexed, incomplete = [], [], []
    for status, old, new in dict.fromkeys(changed):
        if status == "D" or not adapter.TEST_PATH.search(new):
            continue
        before = "" if status in "AC" or not adapter.TEST_PATH.search(old) else weakening.git(root, "show", f"{base}:{old}")
        after = (root / new).read_text(errors="replace") if worktree else weakening.git(root, "show", f"{revision}:{new}")
        bodies = adapter.test_bodies(after)
        previous = adapter.test_bodies(before)
        if not bodies:
            unindexed.append(new)
        for name, body in bodies.items():
            old_body = previous.get(name)
            if body.get("truncated") or (old_body or {}).get("truncated"):
                incomplete.append({"file": new, "line": body["line"], "name": name})
            if not old_body or old_body["lines"] != body["lines"]:
                candidates.append({"file": new, "line": body["line"], "name": name, "kind": "changed" if old_body else "new"})
    return {"base": base, "base_ref": revision_base["ref"], "worktree": worktree, "unindexed_files": sorted(set(unindexed)),
            "incomplete_bodies": incomplete}, candidates


def linked_tests(adapter, snapshot, refs, candidates):
    files_and_lines = {(item["file"], item["line"]) for item in candidates}
    if not files_and_lines:
        return set()
    root = Path(snapshot["path"])
    worktree = snapshot.get("worktree", snapshot["revision"] == snapshot["head"])
    revision = () if worktree else (snapshot["revision"],)
    linked = set()
    for module, suite, name in refs:
        source = adapter.test_source(root, module, suite, name, *revision)
        if source:
            identity = (source["file"], source["line"])
            if identity in files_and_lines:
                linked.add(identity)
    return linked


def counts(candidates, linked):
    kinds = Counter(item["kind"] for item in candidates)
    return {"new": kinds["new"], "changed": kinds["changed"], "linked": linked, "unlinked": len(candidates) - linked}


def build(spec, journal, signed, repositories, primary_adapter):
    recorded, local = references(spec, signed, journal, repositories)
    results, items, local_only = {}, [], []
    for repo, snapshot in repositories.items():
        info = {"path": snapshot["path"], "head": snapshot["revision"]}
        root = Path(snapshot["path"])
        pinned = None if snapshot.get("worktree", snapshot["revision"] == snapshot["head"]) else snapshot["revision"]
        try:
            selected = primary_adapter if repo == "primary" else config.test_index(root, primary_adapter, pinned)
            adapter = adapters.load(selected)
            base = spec["change"].get("base") if repo == "primary" else files.main_branch(root, local=True)
            facts, candidates = compare(adapter, snapshot, base)
            portable = linked_tests(adapter, snapshot, recorded[repo], candidates)
            linked = portable | linked_tests(adapter, snapshot, local[repo] - recorded[repo], candidates)
        except (AttributeError, OSError, TypeError, ValueError, yaml.YAMLError, subprocess.CalledProcessError) as error:
            detail = getattr(error, "stderr", None)
            if isinstance(detail, bytes):
                detail = detail.decode(errors="replace")
            results[repo] = {**info, "error": str(detail or error).strip()}
            continue
        info.update(facts)
        results[repo] = {**info, "adapter": selected, "counts": counts(candidates, len(linked))}
        items.extend({"repo": repo, **item} for item in candidates if (item["file"], item["line"]) not in linked)
        local_only.extend({"repo": repo, **item} for item in candidates if (item["file"], item["line"]) in linked - portable)
    for repo in (spec["change"].get("repos") or [])[1:]:
        if repo not in results:
            results[repo] = {"error": f"репозиторий из change.yaml не передан через --repo-extra {repo}=<путь>[@sha]"}
    total = {key: sum(repo.get("counts", {}).get(key, 0) for repo in results.values()) for key in ("new", "changed", "linked", "unlinked")}
    complete = all(not (repo.get("error") or repo.get("unindexed_files") or repo.get("incomplete_bodies")) for repo in results.values())
    return {"counts": total, "complete": complete, "repositories": results,
            "items": sorted(items, key=by_location), "journal_only": sorted(local_only, key=by_location)}


def by_location(item):
    return item["repo"], item["file"], item["line"]


def summary(report, path):
    counts = report["counts"]
    errors = sum("error" in repo for repo in report["repositories"].values())
    incomplete = sum(len(repo.get("incomplete_bodies", [])) for repo in report["repositories"].values())
    unindexed = sum(len(repo.get("unindexed_files", [])) for repo in report["repositories"].values())
    journals = report.get("journal_only", [])
    state = report.get("state")
    if state == "unavailable" or errors == len(report["repositories"]):
        return (f"Покрытие новых и изменённых тестов не определено — {path}"
                + (f". Репозиториев без результата: {errors}" if errors else ""))
    label = "Прежний отчёт о тестах (устарел)" if state == "stale" else "Новые и изменённые тесты"
    return (f"{label}: новых {counts['new']}, изменённых {counts['changed']}, "
            f"без привязки к применимому сценарию {counts['unlinked']} — {path}"
            + (f". Привязано только локальным журналом: {len(journals)}" if journals else "")
            + (f". Репозиториев без результата: {errors}" if errors else "")
            + (f". Файлов без распознанных тестов: {unindexed}, неясных тел тестов: {incomplete}" if unindexed or incomplete else ""))
