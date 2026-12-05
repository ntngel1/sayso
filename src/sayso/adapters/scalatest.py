from pathlib import Path
import re
import subprocess

TEST_PATH = re.compile(r"(^|/)(test|src/test)/|(Spec|Test)\.scala$")
TEST_LINE = re.compile(r'^(\s*)"((?:[^"\\]|\\.)*)"\s+(should|when|must|can|which|in|ignore)\b')
ASSERT_LINE = re.compile(r'^(?!\s*"(?:[^"\\]|\\.)*"\s+(?:should|when|must|can|which|in|ignore)\b).*'
                         r'(?:\bshould|\bmustBe\b|\bmust\s|\bassert\(|\bassertResult\b|===|\bfail\(|\bintercept\[)')
# pending — только оператором: `val pending = …`, `.pending(` и `Right(pending)` тест не выключают
DISABLED_BODY = re.compile(r"(?:^\s*|\b(?:in|is)\s+|[{;]\s*)pending(?:UntilFixed\b|\s*(?:$|//|[;}]))|(?<![.\w])cancel\(|(?<![.\w])assume\(")
HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.M)
SPEC_CLASS = re.compile(r"^\s*(?:final\s+)?class\s+(\w+)", re.M)
SUCCEEDED = re.compile(r"Tests: succeeded (\d+), failed (\d+)")
FAILED_TEST = re.compile(r"^\[info\] - (?:should |must )?(.+?) \*\*\* FAILED \*\*\*", re.M)
PASSED_TEST = re.compile(r"^\[info\] - (?!.*(?:\*\*\* FAILED \*\*\*|\(pending\)|!!! IGNORED|!!! CANCELED)).+$", re.M)
DISCONNECTED = "sbt server disconnected"
COMPILE_ERROR = re.compile(r"Compilation failed|^\[error\] .+\.scala:\d+:\d+", re.M)
STRING = re.compile(r'""".*?"""|"(?:[^"\\]|\\.)*"')
BODY_TOKEN = re.compile(r'""".*?"""|"(?:[^"\\\n]|\\.)*"|\'(?:[^\'\\\n]|\\.)\'|//[^\n]*|/\*|\*/|[{}]', re.S)
BODY_START = re.compile(r'(?:(?:[\w$]+\.)*[\w$]+(?:\([^{}\n]*\))?\s*)?\{')
BODY_CONTINUATION = re.compile(r'^(?:[.(\[]|[!#%&*+\-/:<=>?@\\^|~]+|(?:catch|else|finally|match|yield)\b)')
OPEN_INTERPOLATION = re.compile(r'(?<!\$)\$\{[^}]*$')
BODY_LIMIT = 60


def git(root, *args):
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True).stdout


def added_lines(root, base, path, head=None):
    diff = git(root, "diff", "-U0", base, *([head] if head else []), "--", path)
    lines = set()
    for match in HUNK.finditer(diff):
        start, count = int(match.group(1)), int(match.group(2) or 1)
        lines.update(range(start, start + count))
    return lines


def declared_tests(text):
    """Тесты `"<имя>" in` и выключенные `"<имя>" ignore` с группой из объемлющих `should`/`when`/…"""
    stack, tests = [], []
    for number, line in enumerate(text.split("\n"), 1):
        match = TEST_LINE.match(line)
        if not match:
            continue
        indent, name, keyword = len(match.group(1)), match.group(2), match.group(3)
        stack = [frame for frame in stack if frame[0] < indent]
        if keyword in ("in", "ignore"):
            tests.append({"group": " / ".join(frame[1] for frame in stack), "name": name, "line": number, "keyword": keyword})
        else:
            stack.append((indent, name))
    return tests


def index_spec(text, added):
    return [{"group": test["group"], "name": test["name"], "line": test["line"], "new": test["line"] in added}
            for test in declared_tests(text) if test["keyword"] == "in"]


def full_name(test):
    return f"{test['group']} / {test['name']}" if test["group"] else test["name"]


def test_names(text):
    """Имена тестов вместе с выключенными через `ignore`: такой тест выключен, а не удалён."""
    return [full_name(test) for test in declared_tests(text)]


def disabled_tests(text):
    """Тесты `ignore`, а также тесты, в теле которых `pending`, `cancel(` или `assume(`; тело без `{` — одна строка."""
    lines = text.split("\n")
    found = []
    for test in declared_tests(text):
        body = test_body(lines, test["line"], None)
        if test["keyword"] == "ignore" or any(DISABLED_BODY.search(STRING.sub('""', line)) for line in body):
            found.append({"name": full_name(test), "line": test["line"]})
    return found


def test_body(lines, start, limit=BODY_LIMIT):
    """Тело без `{` в строке объявления — одна эта строка."""
    first = STRING.sub('""', lines[start - 1])
    return body_from(lines, start, limit)[0] if "{" in first else [lines[start - 1]]


def test_bodies(text):
    """Полные тела тестов по имени, включая выключенные; имя из строки объявления вырезано, чтобы переименование не меняло тело."""
    lines = text.split("\n")
    bodies = {}
    for test in declared_tests(text):
        body, truncated = source_body(lines, test["line"])
        if truncated:
            body = test_body(lines, test["line"], None)
        match = TEST_LINE.match(body[0])
        bodies[full_name(test)] = {"line": test["line"], "truncated": truncated,
                                  "lines": [body[0][:match.start(2)] + body[0][match.end(2):], *body[1:]]}
    return bodies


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


def verdict(log_text, exit_code=0, module=None):
    counts = [(int(ok), int(failed)) for ok, failed in SUCCEEDED.findall(log_text)]
    passed, failed = sum(ok for ok, _ in counts), sum(failed for _, failed in counts)
    if failed:
        return {"status": "killed", "failed": failed, "passed": passed}
    if counts:
        return {"status": "survived" if passed else "no-tests", "failed": 0, "passed": passed}
    failed_lines = FAILED_TEST.findall(log_text)
    if failed_lines:
        return {"status": "killed", "failed": len(failed_lines), "passed": len(PASSED_TEST.findall(log_text)),
                "incomplete": True}
    if COMPILE_ERROR.search(log_text):
        return {"status": "broken", "failed": 0, "passed": 0, "reason": "ошибка компиляции"}
    if re.search(rf"^\[info\] No tests to run for {re.escape(module) + ' / ' if module else ''}", log_text, re.M):
        return {"status": "no-tests", "failed": 0, "passed": 0}
    if DISCONNECTED in log_text:
        reason = DISCONNECTED
    elif exit_code:
        reason = f"код завершения {exit_code}"
    else:
        reason = "нет итоговой строки тестов"
    return {"status": "broken", "failed": 0, "passed": 0, "reason": reason}


def killers(log_text):
    return FAILED_TEST.findall(log_text)


def body_from(lines, start, limit=BODY_LIMIT):
    """Тело до закрывающей скобки уровня строки `"<имя>" in {`; скобки внутри строк не считаются; limit None — без обрезки."""
    body = lines[start - 1:start - 1 + limit if limit else None]
    text = "\n".join(body)
    depth, comments = 0, 0
    for match in BODY_TOKEN.finditer(text):
        token = match.group()
        if token == "/*":
            comments += 1
        elif token == "*/" and comments:
            comments -= 1
        elif comments:
            continue
        elif token.startswith('"') and match.start() and text[match.start() - 1].isalnum() and OPEN_INTERPOLATION.search(token):
            return body[:text.count("\n", 0, match.start()) + 1], True
        elif token == "{":
            depth += 1
        elif token == "}":
            depth -= 1
            if depth <= 0:
                last = text.count("\n", 0, match.start())
                tail = text[match.end():].split("\n", 1)[0].strip()
                following = next((line.strip() for line in body[last + 1:] if line.strip() and not line.lstrip().startswith("//")), "")
                continued = bool(tail and not tail.startswith("//")) or bool(BODY_CONTINUATION.match(following))
                return body[:last + 1], depth != 0 or continued
    return body, True


def source_body(lines, start):
    declaration = TEST_LINE.match(lines[start - 1])
    rest = lines[start - 1][declaration.end():].strip()
    next_line = next((line.lstrip() for line in lines[start:] if line.strip()), "")
    if not BODY_START.match(rest or next_line):
        return [lines[start - 1]], True
    return body_from(lines, start, None)


def test_source(root, module, suite, name, revision=None):
    """Файл и тело теста `name` из сьюта `suite` в рабочем дереве: `{"file", "line", "lines", "truncated"}` или None.
    Модуль — id сборки, папка от него может отличаться: при нескольких файлах сьюта выигрывает путь с пакетом, потом с модулем."""
    root = Path(root)
    simple = suite.rsplit(".", 1)[-1]
    files = (git(root, "ls-tree", "-r", "-z", "--name-only", revision) if revision else
             git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")).split("\0")
    package = suite.replace(".", "/")
    folder = module.replace("-", "_")
    candidates = sorted({path for path in files if Path(path).name == f"{simple}.scala" and (revision or (root / path).is_file())},
                        key=lambda path: (package not in path, folder not in path, path))
    for path in candidates:
        text = git(root, "show", f"{revision}:{path}") if revision else (root / path).read_text(errors="replace")
        for test in index_spec(text, set()):
            full = f"{test['group']} {test['name']}".strip()
            if name in (test["name"], full) or full.endswith(f" {name}"):
                lines, truncated = source_body(text.split("\n"), test["line"])
                return {"file": path, "line": test["line"], "lines": lines, "truncated": truncated}
    return None
