from collections import Counter, defaultdict
from pathlib import Path
import subprocess

import yaml

from sayso import adapters, approvals, config, files, pin_pack, weakening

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


def references(spec, signed, journal, repo_names):
    primary = (spec["change"].get("repos") or ["primary"])[0]
    aliases = {**{name: name for name in repo_names}, primary: "primary"}
    available = applicable(spec, signed)
    tests = [test for item in available.values() for test in item.get("tests") or []]
    tests += [test for note in journal if note.get("scenario") in available for test in note.get("tests") or []]
    found = defaultdict(set)
    for test in tests:
        key = pin_pack.test_key(test)
        module, suite, name = key.values()
        prefix, separator, rest = module.partition("/")
        scoped = separator and prefix in aliases
        repo = aliases.get(test.get("repo")) if test.get("repo") else aliases[prefix] if scoped else "primary"
        if repo and suite and name and (not scoped or aliases[prefix] == repo):
            found[repo].add((rest if scoped else module, suite, name))
    return found


def compare(adapter, snapshot, reference):
    root = Path(snapshot["path"])
    revision = snapshot["revision"]
    worktree = revision == snapshot["head"]
    if not reference:
        raise ValueError("не указана база сравнения")
    base = files.git(root, "merge-base", reference, revision).strip()
    if not base:
        raise ValueError(f"нет общего предка с {reference}")
    changed = weakening.changed_tests(root, base, None if worktree else revision, adapter.TEST_PATH)
    if worktree:
        changed += [("A", path, path) for path in snapshot.get("untracked_tests", {}) if adapter.TEST_PATH.search(path)]
    candidates, unindexed, incomplete = [], [], []
    for status, old, new in changed:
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
    return {"base": base, "base_ref": reference, "worktree": worktree, "unindexed_files": sorted(set(unindexed)),
            "incomplete_bodies": incomplete}, candidates


def linked_tests(adapter, snapshot, refs, candidates):
    files_and_lines = {(item["file"], item["line"]) for item in candidates}
    if not files_and_lines:
        return set()
    root = Path(snapshot["path"])
    revision = () if snapshot["revision"] == snapshot["head"] else (snapshot["revision"],)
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
    refs = references(spec, signed, journal, repositories)
    results, items = {}, []
    for repo, snapshot in repositories.items():
        info = {"path": snapshot["path"], "head": snapshot["revision"]}
        root = Path(snapshot["path"])
        pinned = snapshot["revision"] if snapshot["revision"] != snapshot["head"] else None
        try:
            selected = primary_adapter if repo == "primary" else config.test_index(root, primary_adapter, pinned)
            adapter = adapters.load(selected)
            base = spec["change"].get("base") if repo == "primary" else files.main_branch(root, local=True)
            facts, candidates = compare(adapter, snapshot, base)
            linked = linked_tests(adapter, snapshot, refs[repo], candidates)
        except (AttributeError, OSError, TypeError, ValueError, yaml.YAMLError, subprocess.CalledProcessError) as error:
            results[repo] = {**info, "error": str(getattr(error, "stderr", None) or error).strip()}
            continue
        info.update(facts)
        results[repo] = {**info, "adapter": selected, "counts": counts(candidates, len(linked))}
        items.extend({"repo": repo, **item} for item in candidates if (item["file"], item["line"]) not in linked)
    total = {key: sum(repo.get("counts", {}).get(key, 0) for repo in results.values()) for key in ("new", "changed", "linked", "unlinked")}
    return {"counts": total, "repositories": results, "items": sorted(items, key=lambda item: (item["repo"], item["file"], item["line"]))}


def summary(report, path):
    counts = report["counts"]
    errors = sum("error" in repo for repo in report["repositories"].values())
    incomplete = sum(len(repo.get("incomplete_bodies", [])) for repo in report["repositories"].values())
    unindexed = sum(len(repo.get("unindexed_files", [])) for repo in report["repositories"].values())
    return (f"Новые и изменённые тесты: новых {counts['new']}, изменённых {counts['changed']}, "
            f"без привязки к применимому сценарию {counts['unlinked']} — {path}"
            + (f". Репозиториев без результата: {errors}" if errors else "")
            + (f". Файлов без распознанных тестов: {unindexed}, неясных тел тестов: {incomplete}" if unindexed or incomplete else ""))
