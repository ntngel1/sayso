import argparse
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import sys

import yaml


BRIDGE = "@deepseek-ai/dsh-hooks-claude-code"
BUNDLE = Path(".dsh/bundles/sayso-hooks")
HOOKS = (("PreToolUse", "write|edit", "guard", 10),
         ("PostToolUse", "write|edit", "draft --dsh", 20),
         ("PostToolUse", "ask_user_question", "chat --dsh", 30),
         ("Stop", None, "stop --dsh", 30))


def sayso_path(explicit):
    found = explicit if explicit else shutil.which("sayso")
    if not found:
        raise ValueError("sayso не найден в PATH: хуки DSH запускают его напрямую, укажи --sayso")
    path = Path(shutil.which(found) or found).resolve()
    if not path.is_file():
        raise ValueError(f"sayso не найден: {path}")
    return path


def dsh_version(explicit):
    if explicit:
        return explicit
    binary = shutil.which("dsh")
    if binary is None:
        return None
    try:
        result = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout.strip() or None


def command(sayso, hook):
    """Хуки DSH живут в профиле и срабатывают в любом проекте: чужой репозиторий без spec/config.yaml пропускается."""
    return f"d=\"${{CLAUDE_PROJECT_DIR:-$PWD}}\"; [ -f \"$d/spec/config.yaml\" ] || exit 0; exec {shlex.quote(str(sayso))} hook {hook}"


def hooks(sayso):
    config = {}
    for event, matcher, hook, timeout in HOOKS:
        group = {"hooks": [{"type": "command", "command": command(sayso, hook), "timeout": timeout}]}
        config.setdefault(event, []).append({"matcher": matcher, **group} if matcher else group)
    return {"hooks": config}


def package(version):
    return {"name": "@local/dsh-sayso-hooks", "version": "1.0.0", "private": True, "type": "module",
            "description": "Хуки sayso для DeepSeek Harness",
            "files": ["cordis.patch.yml", "hooks.json"],
            "dsh": {"bundle": {"patch": "./cordis.patch.yml"}},
            **({"dependencies": {BRIDGE: version}} if version else {})}


def patch(config):
    return [{"insert": [{"id": "sayso-hooks", "name": BRIDGE, "config": {"configPath": str(config)}}]}]


def install(repo, sayso=None, version=None):
    repo = Path(repo).resolve()
    if not (repo / ".git").exists():
        raise ValueError(f"Не корень git-репозитория: {repo}")
    sayso = sayso_path(sayso)
    bundle = repo / BUNDLE
    config = bundle / "hooks.json"
    files = {
        config: json.dumps(hooks(sayso), ensure_ascii=False, indent=2) + "\n",
        bundle / "cordis.patch.yml": yaml.safe_dump(patch(config), allow_unicode=True, sort_keys=False),
        bundle / "package.json": json.dumps(package(version), ensure_ascii=False, indent=2) + "\n",
    }
    bundle.mkdir(parents=True, exist_ok=True)
    for path, text in files.items():
        path.write_text(text)
    return bundle


def main(argv=None, prog=None):
    parser = argparse.ArgumentParser(prog=prog, description="Собрать бандл DSH с хуками sayso поверх моста Claude Code hooks")
    parser.add_argument("--repo", default=".", help="корень проверяемого проекта")
    parser.add_argument("--sayso", help="путь к sayso для команд хуков; по умолчанию — из PATH")
    parser.add_argument("--dsh-version", help="версия DSH для зависимости моста; по умолчанию — из `dsh --version`")
    args = parser.parse_args(argv)
    version = dsh_version(args.dsh_version)
    try:
        bundle = install(args.repo, sayso=args.sayso, version=version)
    except (OSError, ValueError, TypeError) as error:
        print(f"setup-dsh: {error}", file=sys.stderr)
        return 1
    print(f"DeepSeek Harness: бандл собран в {bundle}")
    print(f"Установка: Plugins → Add plugin → {bundle}, либо plugin_manager install_bundle с этим каталогом.")
    if version is None:
        print(f"Версия DSH не определена: {BRIDGE} не записан в зависимости — он должен уже стоять в профиле.")
    print("Скилл review-pack DSH читает из ~/.agents/skills; его ставит `sayso setup-codex --repo <проект>`.")
    return 0
