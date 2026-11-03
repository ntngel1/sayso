from pathlib import Path
import re
import subprocess

TEST_PATH = re.compile(r"(^|/)(test|src/test)/|(Spec|Test)\.scala$")
TEST_LINE = re.compile(r'^(\s*)"((?:[^"\\]|\\.)*)"\s+(should|when|must|can|which|in)\b')
HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.M)
SPEC_CLASS = re.compile(r"^\s*(?:final\s+)?class\s+(\w+)", re.M)
SUCCEEDED = re.compile(r"Tests: succeeded (\d+), failed (\d+)")
FAILED_TEST = re.compile(r"^\[info\] - (?:should |must )?(.+?) \*\*\* FAILED \*\*\*", re.M)
COMPILE_ERROR = re.compile(r"Compilation failed|^\[error\] .+\.scala:\d+:\d+", re.M)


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


def index(root, base, head=None):
    root = Path(root)
    head_sha = git(root, "rev-parse", head or "HEAD").strip()
    base = git(root, "merge-base", base, head_sha).strip()
    if head:
        untracked = set()
        changed = set(git(root, "diff", "--name-only", base, head_sha).split())
        exists = lambda path: subprocess.run(["git", "cat-file", "-e", f"{head_sha}:{path}"], cwd=root).returncode == 0
        read = lambda path: git(root, "show", f"{head_sha}:{path}")
    else:
        untracked = set(git(root, "ls-files", "--others", "--exclude-standard").split())
        changed = set(git(root, "diff", "--name-only", base).split()) | untracked
        exists = lambda path: (root / path).exists()
        read = lambda path: (root / path).read_text(errors="replace")
    specs = sorted(path for path in changed if re.search(r"(Spec|Test)\.scala$", path) and exists(path))
    items = []
    for path in specs:
        text = read(path)
        added = set(range(1, text.count("\n") + 2)) if path in untracked else added_lines(root, base, path, head_sha if head else None)
        tests = index_spec(text, added)
        if tests:
            classes = SPEC_CLASS.findall(text)
            items.append({"file": path, "spec": classes[0] if classes else Path(path).stem, "tests": tests})
    dirty = not head and (bool(untracked) or bool(specs and git(root, "diff", "--name-only", "HEAD", "--", *specs).strip()))
    return {"head": head_sha, "base": base, "dirty": dirty, "items": items}


def verdict(log_text):
    counts = [(int(ok), int(failed)) for ok, failed in SUCCEEDED.findall(log_text)]
    failed = sum(failed for _, failed in counts)
    if failed:
        return "killed", failed, sum(ok for ok, _ in counts)
    if COMPILE_ERROR.search(log_text):
        return "broken", 0, 0
    if not counts:
        return "no-tests", 0, 0
    return "survived", 0, sum(ok for ok, _ in counts)


def killers(log_text):
    return FAILED_TEST.findall(log_text)
