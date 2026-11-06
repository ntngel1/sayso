import argparse
import json
from pathlib import Path
import re
import subprocess
import sys

from mandate import adapters, config

ASSERT_LIMIT = 5
OLD_HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+\d+(?:,\d+)? @@")


def git(root, *args):
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, errors="replace", check=True).stdout


def changed_tests(root, base, head, test_path):
    """Тестовые файлы diff: (статус, путь в базе, путь в head); переименованный файл сравнивается со своим прошлым."""
    rows = []
    for line in git(root, "diff", "--name-status", "-M", base, head).splitlines():
        status, *paths = line.split("\t")
        if test_path.search(paths[0]) or test_path.search(paths[-1]):
            rows.append((status[0], paths[0], paths[-1]))
    return rows


def removed_asserts(diff, assert_line):
    """Строки-ассерты, удалённые в diff, с номером в базовой версии; строка, добавленная в том же файле дословно, — перенос."""
    removed, added, number = [], set(), None
    for line in diff.split("\n"):
        hunk = OLD_HUNK.match(line)
        if hunk:
            number = int(hunk.group(1))
        elif number is None:
            continue
        elif line.startswith("-"):
            if assert_line.search(line[1:]):
                removed.append({"kind": "removed-assert", "line": number, "text": line[1:].strip()})
            number += 1
        elif line.startswith("+"):
            added.add(line[1:].strip())
    return [finding for finding in removed if finding["text"] not in added]


def file_findings(adapter, root, base, head, status, old, new):
    if status == "D":
        return {"file": old, "findings": [{"kind": "removed-file"}]}
    before = "" if status == "A" else git(root, "show", f"{base}:{old}")
    after = git(root, "show", f"{head}:{new}")
    names = set(adapter.test_names(after))
    findings = [{"kind": "removed-test", "name": name} for name in dict.fromkeys(adapter.test_names(before)) if name not in names]
    was = {test["name"] for test in adapter.disabled_tests(before)}
    findings += [{"kind": "disabled", **test} for test in adapter.disabled_tests(after) if test["name"] not in was]
    asserts = removed_asserts(git(root, "diff", "-U0", "-M", base, head, "--", *dict.fromkeys((old, new))), adapter.ASSERT_LINE)
    more = len(asserts) - ASSERT_LIMIT
    return {"file": new, "findings": findings + asserts[:ASSERT_LIMIT], **({"more": more} if more > 0 else {})}


def detect(adapter, root, base, head=None):
    head = git(root, "rev-parse", head or "HEAD").strip()
    base = git(root, "merge-base", base, head).strip()
    items = [file_findings(adapter, root, base, head, *row) for row in changed_tests(root, base, head, adapter.TEST_PATH)]
    return {"head": head, "base": base, "items": [item for item in items if item["findings"]]}


def finding_text(finding):
    if finding["kind"] == "removed-file":
        return "файл удалён"
    if finding["kind"] == "removed-test":
        return f"удалён тест «{finding['name']}»"
    if finding["kind"] == "disabled":
        return f"выключен тест «{finding['name']}», строка {finding['line']}"
    return f"удалён ассерт, строка {finding['line']}: {finding['text']}"


def item_lines(item):
    return [*map(finding_text, item["findings"]), *([f"и ещё удалённых ассертов: {item['more']}"] if item.get("more") else [])]


def load(path):
    """Файлы с находками из weakening.json."""
    return [item for item in json.loads(Path(path).read_text()).get("items", []) if item.get("findings")]


def report(result):
    if not result["items"]:
        return "Ослаблений нет"
    return "\n".join(line for item in result["items"] for line in [item["file"], *(f"  {text}" for text in item_lines(item))])


def main(argv=None, prog=None):
    parser = argparse.ArgumentParser(prog=prog, description="Ослабленные тесты по diff: удалённые файлы и тесты, выключенные тесты, удалённые ассерты")
    parser.add_argument("--base", required=True, help="ревизия, от общего предка с которой берётся diff")
    parser.add_argument("--head", help="проверяемый коммит; по умолчанию HEAD")
    parser.add_argument("--out", help="записать результат JSON в файл")
    parser.add_argument("--json", action="store_true", help="результат JSON в stdout вместо текста")
    config.add_argument(parser)
    args = parser.parse_args(argv)
    root = config.repo_root()
    try:
        adapter = adapters.load(config.load(args.config, root)["test_index"])
    except (ValueError, FileNotFoundError) as error:
        print(error, file=sys.stderr)
        return 2
    result = detect(adapter, root, args.base, args.head)
    text = json.dumps(result, ensure_ascii=False, indent=1)
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(text + "\n")
    print(text if args.json else report(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
