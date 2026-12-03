import argparse
import hashlib
import json
from pathlib import Path
import shutil
import sys


ASSETS = Path(__file__).parent / "codex_assets"
MANIFEST = ".codex/sayso-install.json"


def read_json(path, default):
    return json.loads(path.read_text()) if path.exists() else default


def digest(data):
    return hashlib.sha256(data).hexdigest()


def merge_hooks(existing, generated):
    commands = {handler["command"] for groups in generated["hooks"].values() for group in groups for handler in group["hooks"]}
    result = {**existing, "hooks": {event: [dict(group, hooks=list(group.get("hooks", []))) for group in groups]
                                     for event, groups in existing.get("hooks", {}).items()}}
    for event, groups in result["hooks"].items():
        for group in groups:
            group["hooks"] = [handler for handler in group["hooks"] if handler.get("command") not in commands]
        result["hooks"][event] = [group for group in groups if group["hooks"]]
    for event, groups in generated["hooks"].items():
        destination = result["hooks"].setdefault(event, [])
        for group in groups:
            identity = {key: value for key, value in group.items() if key != "hooks"}
            matching = next((item for item in destination if {key: value for key, value in item.items() if key != "hooks"} == identity), None)
            if matching is None:
                matching = {**identity, "hooks": []}
                destination.append(matching)
            for handler in group["hooks"]:
                old = next((i for i, item in enumerate(matching["hooks"]) if item.get("command") == handler.get("command")), None)
                if old is None:
                    matching["hooks"].append(handler)
                else:
                    matching["hooks"][old] = handler
    return result


def install(repo, home=None, assets=ASSETS):
    home = Path.home() if home is None else Path(home)
    repo = Path(repo).resolve()
    if not repo.is_dir() or not (repo / ".git").exists():
        raise ValueError(f"Не корень git-репозитория: {repo}")
    if not (assets / ".codex/hooks.json").is_file():
        raise ValueError("Нет конфигурации Codex в сборке: выполни npm run rulesync:generate и пересобери sayso")
    manifest = home / MANIFEST
    owned = read_json(manifest, {})
    files = {str(path.relative_to(assets)): path.read_bytes() for folder in (".agents/skills", ".codex/agents")
             for path in (assets / folder).rglob("*") if path.is_file()}
    for relative, data in files.items():
        path = home / relative
        if path.exists() and path.read_bytes() != data and digest(path.read_bytes()) != owned.get(relative):
            raise ValueError(f"Существующий файл отличается от установленного sayso: {path}; сохрани его изменения перед обновлением")
    hooks = repo / ".codex/hooks.json"
    existing = read_json(hooks, {})
    generated = read_json(assets / ".codex/hooks.json", {})
    merged = merge_hooks(existing, generated)
    options = home / ".review-pack/respond.json"
    responder = {**read_json(options, {}), "backend": "codex"}
    if hooks.exists() and merged != existing:
        backup = hooks.with_name("hooks.json.before-sayso")
        if not backup.exists():
            shutil.copy2(hooks, backup)
    for relative, data in files.items():
        path = home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    for path, data in ((hooks, merged), (options, responder), (manifest, {relative: digest(data) for relative, data in files.items()})):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    return len(files)


def main(argv=None, prog=None):
    parser = argparse.ArgumentParser(prog=prog, description="Установить скилл и агентов sayso пользователю Codex, добавить хуки в проект")
    parser.add_argument("--repo", default=".", help="корень проекта; для linked worktree — основной checkout с .codex/hooks.json")
    args = parser.parse_args(argv)
    try:
        count = install(args.repo)
    except (OSError, ValueError, TypeError) as error:
        print(f"setup-codex: {error}", file=sys.stderr)
        return 1
    print(f"Codex: установлено файлов скилла и агентов {count}; хуки добавлены в {Path(args.repo).resolve() / '.codex/hooks.json'}")
    print("Фоновый ответчик по умолчанию — Codex. Ничего не запущено. В новой сессии проверь и доверь хуки через /hooks.")
    return 0
