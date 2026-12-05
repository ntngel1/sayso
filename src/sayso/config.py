from pathlib import Path
import subprocess

import yaml

DEFAULT_PATH = Path("spec") / "config.yaml"
DEFAULTS = {
    "test_index": None,
    "test_command": None,
    "compile_command": None,
    "cleanup_command": None,
    "lock_file": "/tmp/sayso-{uid}.lock",
    "runs_dir": "local/review-pack/runs",
    "browse_url": "",
    "module_dirs": [],
    "module_order": [],
    "externals": [],
    "integration_note": "",
}


def repo_root(cwd=None):
    return Path(subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=cwd, capture_output=True, text=True,
                               check=True).stdout.strip())


def add_argument(parser):
    parser.add_argument("--config", help=f"конфиг проекта; по умолчанию {DEFAULT_PATH} в корне репозитория")


def load(path, root):
    """Явно указанный конфиг обязан существовать, конфиг по умолчанию — нет: без него работают дефолты."""
    target = Path(path) if path else Path(root) / DEFAULT_PATH
    if not target.exists():
        if path:
            raise FileNotFoundError(f"нет конфига {target}")
        return dict(DEFAULTS)
    data = yaml.safe_load(target.read_text()) or {}
    unknown = data.keys() - DEFAULTS.keys()
    if unknown:
        raise ValueError(f"{target}: неизвестные ключи {sorted(unknown)}")
    return {**DEFAULTS, **data}


def test_index(root, fallback, revision=None):
    if not revision:
        return load(None, root)["test_index"] or fallback
    git = ["git", "-C", str(root)]
    path = DEFAULT_PATH.as_posix()
    exists = subprocess.check_output([*git, "ls-tree", revision, "--", path], stderr=subprocess.PIPE)
    if not exists:
        return fallback
    text = subprocess.check_output([*git, "show", f"{revision}:{path}"], text=True, stderr=subprocess.PIPE)
    data = yaml.safe_load(text) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{revision}:{path}: нужен словарь настроек")
    return data.get("test_index") or fallback
