import hashlib
from pathlib import Path
import re
import subprocess

import yaml

from sayso import adapters, config, rounds

MANIFEST = "inputs.json"
EXTRA_SHA = re.compile(r"^(.*)@([0-9a-fA-F]{7,40})$")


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


def repository(path, revision, test_path):
    head = git(path, "rev-parse", "HEAD").decode().strip()
    tree = git(path, "diff", "--binary", "--no-ext-diff", "--no-textconv", "HEAD")
    untracked = git(path, "ls-files", "-z", "--others", "--exclude-standard").decode().split("\0") if test_path else []
    return {"path": str(Path(path).resolve()), "head": head,
            "revision": git(path, "rev-parse", f"{revision}^{{commit}}").decode().strip() if revision else head,
            "tracked_diff": hashlib.sha256(tree).hexdigest() if tree else None,
            "untracked_tests": {name: digest(Path(path) / name) for name in untracked if test_path.search(name)}}


def capture(saved):
    root = Path(saved["repo"])
    spec_dir = Path(saved["spec"])
    spec_root = spec_dir.parent.parent if spec_dir.parent.name == "changes" else spec_dir
    mutations = mutation_paths(saved.get("mutations"))
    config_path = saved.get("config") or None
    index = config.load(config_path, root)["test_index"]
    test_path = adapters.load(index).TEST_PATH if index else None
    extras = repo_extras(saved.get("repo_extra"))
    paths = [*spec_root.rglob("*.yaml"), Path(saved["journal"]), *mutations,
             Path(config_path or root / config.DEFAULT_PATH)]
    paths += [Path(path) / config.DEFAULT_PATH for path, _ in extras.values()]
    paths += [Path(saved[key]) for key in ("judge", "weakening", "slots") if saved.get(key)]
    if saved.get("verify"):
        paths += [Path(saved["verify"]) / name for name in ("compare.yaml", "claims.json", "assumptions.json", "decisions.json", "mutations.json")]
    return {"repositories": {"primary": repository(root, saved.get("head"), test_path),
                             **{name: repository(path, revision, extra_test_path(path, index, test_path))
                                for name, (path, revision) in extras.items()}},
            "files": {str(path.resolve()): digest(path) for path in sorted(set(paths))},
            "mutation_order": [str(path.resolve()) for path in mutations],
            "options": {key: saved.get(key) or "" for key in ("rework_done", "title", "subtitle", "experiment")}}


def extra_test_path(path, index, default):
    try:
        selected = config.test_index(path, index)
        return adapters.load(selected).TEST_PATH if selected else None
    except (AttributeError, OSError, ValueError, yaml.YAMLError):
        return default


def differences(pack, saved):
    built = rounds.read_complete_json(pack / MANIFEST)
    if not built:
        return {"manifest": "нет списка входов сборки"}
    try:
        current = capture(saved)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        detail = getattr(error, "stderr", b"") or b""
        return {"error": detail.decode(errors="replace").strip() or str(error)}
    changed = {}
    for group in ("repositories", "files", "options"):
        before, now = built.get(group) or {}, current[group]
        keys = sorted(key for key in before.keys() | now.keys() if before.get(key) != now.get(key))
        if keys:
            changed[group] = keys
    if built.get("mutation_order") != current["mutation_order"]:
        changed["mutation_order"] = True
    page = built.get("page") or {}
    if not page or any(not sha or sha != digest(Path(path)) for path, sha in page.items()):
        changed["page"] = "нет готовой страницы для этих входов"
    return changed


def publish_page(pack, inputs, html):
    if inputs and rounds.read_complete_json(pack / MANIFEST) == inputs:
        paths = (html, html.parent / "data.json", html.parent / "pack.json")
        rounds.write_json(pack / MANIFEST, {**inputs, "page": {str(path.resolve()): digest(path) for path in paths}})
