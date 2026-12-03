import argparse
import json
from pathlib import Path
import sys

from sayso.codex_setup import ASSETS as CODEX_ASSETS, digest, read_json


ASSETS = Path(__file__).parent / "opencode_assets"


def install(repo, assets=ASSETS, skill_assets=CODEX_ASSETS):
    repo = Path(repo).resolve()
    if not repo.is_dir() or not (repo / ".git").exists():
        raise ValueError(f"Не корень git-репозитория: {repo}")
    skill = skill_assets / ".agents/skills/review-pack"
    if not (skill / "SKILL.md").is_file():
        raise ValueError("Нет скилла в сборке: выполни npm run rulesync:generate")
    files = {f".opencode/skills/review-pack/{path.relative_to(skill)}": path.read_bytes()
             for path in skill.rglob("*") if path.is_file()}
    files.update({f".opencode/plugins/sayso/{path.name}": path.read_bytes() for path in assets.iterdir() if path.is_file()})
    files[".opencode/plugins/sayso/command.json"] = (json.dumps([sys.executable, "-m", "sayso.cli"]) + "\n").encode()
    manifest = repo / ".opencode/sayso-install.json"
    if manifest.is_symlink():
        raise ValueError(f"Манифест установки — symlink: {manifest}")
    owned = read_json(manifest, {})
    if not isinstance(owned, dict):
        raise ValueError(f"Повреждён манифест установки: {manifest}")
    for relative, data in files.items():
        path = repo / relative
        if path.is_symlink() or (path.exists() and (not path.is_file() or
                (path.read_bytes() != data and digest(path.read_bytes()) != owned.get(relative)))):
            raise ValueError(f"Существующий файл отличается от установленного sayso: {path}; сохрани его изменения перед обновлением")
        if any(parent.is_symlink() for parent in path.parents if parent.is_relative_to(repo) and parent != repo):
            raise ValueError(f"Каталог установки — symlink: {path}")
    for relative, data in files.items():
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    manifest.write_text(json.dumps({relative: digest(data) for relative, data in files.items()}, ensure_ascii=False, indent=2) + "\n")
    return len(files)


def main(argv=None, prog=None):
    parser = argparse.ArgumentParser(prog=prog, description="Подключить скилл и плагин sayso к OpenCode V2 в проекте")
    parser.add_argument("--repo", default=".", help="корень git-репозитория или worktree")
    args = parser.parse_args(argv)
    try:
        count = install(args.repo)
    except (OSError, ValueError, TypeError) as error:
        print(f"setup-opencode: {error}", file=sys.stderr)
        return 1
    print(f"OpenCode V2: установлено файлов {count} в {Path(args.repo).resolve() / '.opencode'}")
    print("Начни новую сессию и вызови @review-pack. Подписи — на странице sayso или через question в чате. Ответчик не запущен и не настроен.")
    return 0
