import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

TIMEOUT = 8
BUDGET = 24
MAX_IDS = 8


class HookError(Exception):
    pass


class OutOfTime(Exception):
    pass


DEADLINE = time.monotonic() + BUDGET


def run(command, cwd):
    left = DEADLINE - time.monotonic()
    if left <= 0:
        raise OutOfTime
    try:
        result = subprocess.run(command, cwd=cwd, capture_output=True, text=True, timeout=min(TIMEOUT, left))
    except subprocess.TimeoutExpired as error:
        if left < TIMEOUT:
            raise OutOfTime from error
        raise HookError(f"{' '.join(command[:3])}: {error}") from error
    except OSError as error:
        raise HookError(f"{' '.join(command[:3])}: {error}") from error
    return result


def checked(command, cwd, ok=(0,)):
    result = run(command, cwd)
    if result.returncode not in ok:
        raise HookError(f"{' '.join(command[:3])}: код {result.returncode}, {result.stderr.strip()[:200]}")
    return result.stdout


def read_json(path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}


def read_args(path):
    """Хук идёт под системным python3 без pyyaml, а pack.yaml — плоский словарь строк из yaml.safe_dump."""
    saved = {}
    for line in path.read_text().splitlines():
        key, sep, value = line.partition(": ")
        if not sep:
            key, value = line.rstrip(":"), ""
        if value.startswith("'"):
            value = value[1:-1].replace("''", "'")
        elif value.startswith('"'):
            value = json.loads(value)
        saved[key.strip()] = value
    return saved


def task_pack(path, cwd):
    """Старые пакеты без pack.yaml, пакеты других worktree и заархивированные спеки агент этого хода не исправит."""
    if not (path / "pack.json").exists() or not (path / "pack.yaml").exists():
        return None
    saved = read_args(path / "pack.yaml")
    if not saved.get("repo") or Path(saved["repo"]).resolve() != cwd or not Path(saved.get("spec") or "").is_dir():
        return None
    return saved


def find_packs(cwd):
    home = Path(os.environ.get("REVIEW_PACK_HOME", Path.home() / ".review-pack"))
    registered = [Path(pack.get("inputs", "")) for pack in read_json(home / "packs.json").values() if isinstance(pack, dict)]
    local = [path.parent for path in sorted((cwd / "local" / "review-pack").glob("*/pack.json"))]
    candidates = dict.fromkeys(path.resolve() for path in registered + local if path.is_relative_to(cwd))
    return [(path, saved) for path in candidates for saved in [task_pack(path, cwd)] if saved]


def stale_ids(pack, repo):
    output = checked(["mandate", "validate", "stale", "--inputs", str(pack)], repo).splitlines()
    return [line.split(": ", 1)[0] for line in output[:-1] if ": " in line]


def debt_line(pack, saved):
    mutations = ["--mutations", saved["mutations"]] if saved.get("mutations") else []
    output = checked(["mandate", "gate", "--spec", saved["spec"], *mutations, "--json"], saved["repo"], ok=(0, 1))
    result = json.loads(output)
    return f"{pack}: долг: {result['total']} ({result['verdict']}) — ждёт владельца, хук его не блокирует"


def check(pack, saved):
    head = read_json(pack / "pack.json").get("head") or ""
    if not head:
        return []
    found = []
    current = checked(["git", "-C", saved["repo"], "rev-parse", "HEAD"], saved["repo"]).strip()
    if not current.startswith(head):
        found.append(f"{pack}: собран не на голове worktree ({head[:9]}, а HEAD {current[:9]}), пересобери: `mandate rebuild {pack}`")
    ids = stale_ids(pack, saved["repo"])
    if ids:
        more = f" и ещё {len(ids) - MAX_IDS}" if len(ids) > MAX_IDS else ""
        found.append(f"{pack}: пункты устарели: {', '.join(ids[:MAX_IDS])}{more}, перепроверь их и пересобери: `mandate rebuild {pack}`")
    return found + [debt_line(pack, saved)] if found else []


def main():
    try:
        event = json.load(sys.stdin)
    except json.JSONDecodeError:
        return 0
    if not isinstance(event, dict) or event.get("stop_hook_active"):
        return 0
    cwd = Path(event.get("cwd") or os.getcwd()).resolve()
    packs = find_packs(cwd)
    if not packs or not shutil.which("mandate"):
        return 0
    found = []
    try:
        for done, (pack, saved) in enumerate(packs):
            found += check(pack, saved)
    except OutOfTime:
        print(f"mandate stop-хук: не успел проверить {len(packs) - done} пакетов", file=sys.stderr)
    except (HookError, OSError, ValueError, KeyError) as error:
        print(f"mandate stop-хук пропущен: {error}", file=sys.stderr)
        return 0
    if found:
        print(json.dumps({"decision": "block", "reason": "\n".join(found)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
