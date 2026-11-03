#!/usr/bin/env python3
import argparse
import json
from pathlib import Path
import re
import subprocess
import sys

TEST_LINE = re.compile(r'^(\s*)"((?:[^"\\]|\\.)*)"\s+(should|when|must|can|which|in)\b')
HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.M)
SPEC_CLASS = re.compile(r"^\s*(?:final\s+)?class\s+(\w+)", re.M)


def git(root, *args):
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True).stdout


def added_lines(root, base, path, head=None):
    diff = git(root, "diff", "-U0", base, *([head] if head else []), "--", path)
    lines = set()
    for match in HUNK.finditer(diff):
        start, count = int(match.group(1)), int(match.group(2) or 1)
        lines.update(range(start, start + count))
    return lines


def index_spec(text, added):
    stack, tests = [], []
    for number, line in enumerate(text.split("\n"), 1):
        match = TEST_LINE.match(line)
        if not match:
            continue
        indent, name, keyword = len(match.group(1)), match.group(2), match.group(3)
        stack = [frame for frame in stack if frame[0] < indent]
        if keyword == "in":
            tests.append({"group": " / ".join(frame[1] for frame in stack), "name": name, "line": number,
                          "new": number in added})
        else:
            stack.append((indent, name))
    return tests


def main():
    parser = argparse.ArgumentParser(description="Собирает имена тестов изменённых спеков как оглавление правил")
    parser.add_argument("--base", default="origin/master", help="ревизия, от общего предка с которой берётся diff")
    parser.add_argument("--out", required=True, help="куда записать JSON")
    parser.add_argument("--head", help="проверяемый коммит; без него — рабочее дерево с незакоммиченными правками")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    head = git(root, "rev-parse", args.head or "HEAD").strip()
    base = git(root, "merge-base", args.base, head).strip()
    if args.head:
        untracked = set()
        changed = set(git(root, "diff", "--name-only", base, head).split())
        exists = lambda path: subprocess.run(["git", "cat-file", "-e", f"{head}:{path}"], cwd=root).returncode == 0
        read = lambda path: git(root, "show", f"{head}:{path}")
    else:
        untracked = set(git(root, "ls-files", "--others", "--exclude-standard").split())
        changed = set(git(root, "diff", "--name-only", base).split()) | untracked
        exists = lambda path: (root / path).exists()
        read = lambda path: (root / path).read_text(errors="replace")
    specs = sorted(path for path in changed if re.search(r"(Spec|Test)\.scala$", path) and exists(path))
    index = []
    for path in specs:
        text = read(path)
        added = set(range(1, text.count("\n") + 2)) if path in untracked else added_lines(root, base, path, head if args.head else None)
        tests = index_spec(text, added)
        if tests:
            classes = SPEC_CLASS.findall(text)
            index.append({"file": path, "spec": classes[0] if classes else Path(path).stem, "tests": tests})
    dirty = not args.head and (bool(untracked) or bool(specs and git(root, "diff", "--name-only", "HEAD", "--", *specs).strip()))
    Path(args.out).write_text(json.dumps({"head": head, "base": base, "dirty": dirty, "items": index}, ensure_ascii=False, indent=1))
    total = sum(len(spec["tests"]) for spec in index)
    print(f"Спеков: {len(index)}, тестов: {total}, новых: {sum(t['new'] for s in index for t in s['tests'])} → {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
