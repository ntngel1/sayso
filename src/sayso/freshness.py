import hashlib
from pathlib import Path
import re
import subprocess

import yaml

from sayso import adapters, config, rounds

MANIFEST = "inputs.json"
EXTRA_SHA = re.compile(r"^(.*)@([0-9a-fA-F]{7,40})$")
TASK_OUTPUTS = frozenset({"assumptions.json", "claims.json", "decided.json", "decisions.json", "product.json", "scope.json", "task.json",
                          "test-coverage.json", "tour.json"})
PAGE_DATA = frozenset({"data.json", "pack.json"})
PAGE_CHECKS = frozenset({"page-check.json", "draft-check.json"})
SHA256 = re.compile(r"[0-9a-f]{64}")


def repo_extras(value):
    extras = {}
    for part in (part.strip() for part in (value or "").split(",") if part.strip()):
        prefix, _, rest = part.partition("=")
        pinned = EXTRA_SHA.match(rest)
        extras[prefix] = (pinned.group(1), pinned.group(2)) if pinned else (rest, None)
    return extras


def mutation_paths(value):
    paths = []
    for path in (Path(part.strip()) for part in (value or "").split(",") if part.strip()):
        paths.extend(sorted(path.rglob("mutations.json")) if path.is_dir() else [path])
    return sorted(paths, key=lambda path: (path.stat().st_mtime_ns if path.is_file() else -1, path))


def digest(path):
    if not path.is_file():
        return None
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=True).stdout


def repository(path, revision, test_path, pinned=False):
    head = git(path, "rev-parse", "HEAD").decode().strip()
    resolved = git(path, "rev-parse", f"{revision}^{{commit}}").decode().strip() if revision else head
    tree = git(path, "diff", "--binary", "--no-ext-diff", "--no-textconv", "HEAD")
    worktree = not pinned and resolved == head
    untracked = git(path, "ls-files", "-z", "--others", "--exclude-standard").decode().split("\0") if test_path and worktree else []
    return {"path": str(Path(path).resolve()), "head": head,
            "revision": resolved, "worktree": worktree,
            "tracked_diff": hashlib.sha256(tree).hexdigest() if tree else None,
            "untracked_tests": {name: digest(Path(path) / name) for name in untracked if test_path.search(name)}}


def comparison(path, reference, revision):
    result = {"ref": str(reference or ""), "base": None}
    if reference:
        resolved = subprocess.run(["git", "-C", str(path), "merge-base", str(reference), revision], capture_output=True, text=True)
        result["base"] = resolved.stdout.strip() or None
        if resolved.returncode:
            result["error"] = resolved.stderr.strip() or f"нет общего предка с {reference}"
    else:
        result["error"] = "не указана база сравнения"
    return result


def capture(saved):
    from sayso import files

    root = Path(saved["repo"])
    spec_dir = Path(saved["spec"])
    spec_root = spec_dir.parent.parent if spec_dir.parent.name == "changes" else spec_dir
    mutations = mutation_paths(saved.get("mutations"))
    config_path = saved.get("config") or None
    index = config.load(config_path, root)["test_index"]
    test_path = adapters.load(index).TEST_PATH if index else None
    extras = repo_extras(saved.get("repo_extra"))
    paths = [*spec_root.rglob("*.yaml"), *mutations, Path(config_path or root / config.DEFAULT_PATH)]
    paths += [Path(path) / config.DEFAULT_PATH for path, revision in extras.values() if not revision]
    paths += [Path(saved[key]) for key in ("journal", "judge", "weakening", "slots") if saved.get(key)]
    if saved.get("verify"):
        paths += [Path(saved["verify"]) / name for name in ("compare.yaml", "claims.json", "assumptions.json", "decisions.json", "mutations.json")]
    change = spec_dir / "change.yaml"
    spec_base = (yaml.safe_load(change.read_text()) or {}).get("base") if change.is_file() else None
    primary = repository(root, saved.get("head"), test_path)
    repositories = {"primary": {**primary, "comparison": comparison(root, spec_base, primary["revision"])}}
    for name, (path, revision) in extras.items():
        entry = repository(path, revision, extra_test_path(path, index, test_path), pinned=bool(revision))
        repositories[name] = {**entry, "comparison": comparison(path, files.main_branch(path, local=True), entry["revision"])}
    return {"repositories": repositories,
            "files": {str(path.resolve()): digest(path) for path in sorted(set(paths))},
            "mutation_order": [str(path.resolve()) for path in mutations],
            "options": {key: saved.get(key) or "" for key in ("rework_done", "title", "subtitle", "experiment", "head")}}


def extra_test_path(path, index, default):
    try:
        selected = config.test_index(path, index)
        return adapters.load(selected).TEST_PATH if selected else None
    except (AttributeError, OSError, ValueError, yaml.YAMLError):
        return default


def valid_output_hashes(values):
    return all(isinstance(digest, str) and SHA256.fullmatch(digest) for digest in values.values())


def manifest_error(built):
    if not isinstance(built, dict) or not built:
        return f"{MANIFEST}: нет списка входов сборки"
    for group in ("repositories", "files", "options", "outputs"):
        if not isinstance(built.get(group), dict):
            return f"{MANIFEST}: требуется словарь {group}"
    if "primary" not in built["repositories"]:
        return f"{MANIFEST}: в repositories нет primary"
    if not isinstance(built.get("mutation_order"), list):
        return f"{MANIFEST}: требуется список mutation_order"
    outputs = built["outputs"]
    missing = TASK_OUTPUTS - outputs.keys()
    if missing:
        return f"{MANIFEST}: в outputs нет хэшей {', '.join(sorted(missing))}"
    if not valid_output_hashes(outputs) or any(Path(path).name != path for path in outputs):
        return f"{MANIFEST}: некорректные пути или хэши в outputs"
    page = built.get("page", {})
    if not isinstance(page, dict) or not valid_output_hashes(page):
        return f"{MANIFEST}: некорректные хэши в page"
    if page:
        names = {Path(path).name for path in page}
        if not PAGE_DATA <= names or not names - PAGE_DATA - PAGE_CHECKS:
            return f"{MANIFEST}: в page нужны хэши HTML, data.json и pack.json"
    return ""


def differences(pack, saved):
    built = rounds.read_complete_json(pack / MANIFEST)
    if error := manifest_error(built):
        return {"manifest": error}
    try:
        current = capture(saved)
    except (AttributeError, OSError, TypeError, ValueError, yaml.YAMLError, subprocess.CalledProcessError) as error:
        detail = getattr(error, "stderr", b"") or b""
        return {"error": (detail.decode(errors="replace") if isinstance(detail, bytes) else detail).strip() or str(error)}
    changed = {}
    for group in ("repositories", "files", "options"):
        before, now = built.get(group) or {}, current[group]
        keys = sorted(key for key in before.keys() | now.keys() if before.get(key) != now.get(key))
        if keys:
            changed[group] = keys
    if built.get("mutation_order") != current["mutation_order"]:
        changed["mutation_order"] = True
    outputs = built.get("outputs") or {}
    invalid = [name for name, sha in outputs.items() if not sha or sha != digest(pack / name)]
    if invalid:
        changed["outputs"] = sorted(invalid)
    page = built.get("page") or {}
    if not page or any(not sha or sha != digest(Path(path)) for path, sha in page.items()):
        changed["page"] = "нет готовой страницы для этих входов"
    return changed


def publish_page(pack, inputs, html):
    if inputs and rounds.read_complete_json(pack / MANIFEST) == inputs:
        paths = [html, html.parent / "data.json", html.parent / "pack.json"]
        paths.extend(path for path in (pack / "page-check.json", pack / "draft-check.json") if path.is_file())
        rounds.write_json(pack / MANIFEST, {**inputs, "page": {str(path.resolve()): digest(path) for path in paths}})
