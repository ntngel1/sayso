from pathlib import Path
import subprocess

import yaml

from sayso import approvals, archive, files


def capability_of(change, folder):
    """Capability задачи по умолчанию; без поля в change.yaml — имя задачи строчными, чтобы влитая старая папка где-то действовала."""
    return change.get("capability") or str(change.get("task") or Path(folder).name).lower()


def amendment_capabilities(change):
    return {item["id"]: item["capability"] for item in change.get("amendments") or []
            if isinstance(item, dict) and item.get("id") and item.get("capability")}


def read_change(folder):
    path = Path(folder) / "change.yaml"
    return (yaml.safe_load(path.read_text()) or {}) if path.exists() else {}


def merged(spec_root, own=None):
    """[(папка, change)] spec/changes, кроме своей и брошенных: всё остальное пришло из основной ветки, значит влито."""
    folder = Path(spec_root) / "changes"
    if not folder.is_dir():
        return []
    found = [(path, read_change(path)) for path in sorted(folder.iterdir()) if path.is_dir() and path.name != own]
    return [(path, change) for path, change in found if not approvals.abandoned(change)]


def landed(spec_root, own=None):
    """Влитые строго: change.yaml папки есть в основной ветке, — незаконченная задача своей ветки сюда не попадает."""
    root = Path(spec_root).resolve()
    try:
        repo = Path(files.git(root if root.is_dir() else root.parent, "rev-parse", "--show-toplevel").strip()).resolve()
    except (OSError, subprocess.CalledProcessError):
        raise ValueError(f"{root}: не в git-репозитории")
    main = files.main_branch(repo, local=True)
    if not main:
        raise ValueError(f"{repo}: нет основной ветки — ни origin/HEAD, ни origin/master, origin/main, master, main")
    prefix = (root / "changes").relative_to(repo).as_posix()
    listed = set(files.git(repo, "ls-tree", "-r", "-z", "--name-only", main, "--", prefix).split("\0"))
    return [(path, change) for path, change in merged(root, own) if f"{prefix}/{path.name}/change.yaml" in listed]


def fallbacks(spec_root, own=None):
    """Влитые задачи без capability в change.yaml: [(задача, запасная capability)]."""
    return [(path.name, capability_of(change, path)) for path, change in merged(spec_root, own) if not change.get("capability")]


def folded(folder, change):
    """Подписанное влитой задачи по capability — тем же отбором и свёрткой, что у archive."""
    return archive.plan(folder, capability_of(change, folder), amendment_capabilities(change))[0]


def compressed(spec_root):
    """Сжатые capability spec/<имя>/ — то, что влил archive."""
    root = Path(spec_root)
    if not root.is_dir():
        return {}
    return {path.name: {kind: archive.read_list(path / approvals.DRAFT_FILES[kind]) for kind in archive.KINDS}
            for path in sorted(root.iterdir()) if path.is_dir() and path.name != "changes"
            and any((path / approvals.DRAFT_FILES[kind]).exists() for kind in archive.KINDS)}


def supersede(spec):
    """`superseded_by` вычисляется из replaces и supersedes действующих пунктов; явное в сжатых файлах остаётся."""
    for kind, field in archive.REPLACES.items():
        index = {item.get("id"): item for items in spec.values() for item in items[kind]}
        for item in [item for items in spec.values() for item in items[kind] if item.get(field)]:
            if item[field] in index:
                index[item[field]]["superseded_by"] = item["id"]


def read(spec_root, own=None):
    """Действующая спека {capability: {вид: [пункты]}}: сжатые spec/<capability>/ и подписанное влитых папок spec/changes."""
    spec = compressed(spec_root)
    for folder, change in merged(spec_root, own):
        for name, items in folded(folder, change).items():
            target = spec.setdefault(name, {kind: [] for kind in archive.KINDS})
            for kind in archive.KINDS:
                target[kind] = archive.merge_items(target[kind], items[kind])
    supersede(spec)
    return spec


def items_by_id(draft):
    """Пункты действующей спеки по виду и id — для replaces и supersedes черновика; None — черновик не в spec/changes."""
    draft = Path(draft).resolve()
    if draft.parent.name != "changes":
        return None
    spec = read(draft.parent.parent, draft.name)
    return {kind: {item.get("id"): item for items in spec.values() for item in items[kind]} for kind in archive.KINDS}


def commit_files(folder):
    """Файлы коммитов, трогавших папку задачи, без спеки, документов и local/ и без удалённых с тех пор."""
    folder = Path(folder).resolve()
    root = folder.parent.parent.parent
    listed = files.git(root, "log", "--format=", "--name-only", "--full-diff", "--", folder.relative_to(root).as_posix()).split()
    return sorted({path for path in listed if not path.startswith(files.NOT_CODE) and (root / path).is_file()})


def task_files(folder):
    """files.yaml задачи; его нет — файлы её коммитов; вне git — ничего."""
    listed = files.read(folder)
    if listed is not None:
        return listed
    try:
        return commit_files(folder)
    except (OSError, ValueError, subprocess.CalledProcessError):
        return []


def capability_files(spec_root, own=None):
    """{capability: [файлы]}: files.yaml сжатых capability и файлы влитых задач — в capability задачи и capability её поправок."""
    root = Path(spec_root)
    found = {path.name: files.read(path) for path in sorted(root.iterdir())
             if path.is_dir() and path.name != "changes" and (path / files.FILES).exists()} if root.is_dir() else {}
    for folder, change in merged(spec_root, own):
        paths = task_files(folder)
        for name in dict.fromkeys([capability_of(change, folder), *folded(folder, change)]):
            found[name] = sorted({*(found.get(name) or []), *paths})
    return dict(sorted(found.items()))
