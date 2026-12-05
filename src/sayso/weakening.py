import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys

import yaml

from sayso import adapters, approvals, config, effective

ASSERT_LIMIT = 5
KEY_LENGTH = 10
OLD_HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+\d+(?:,\d+)? @@")
NAMED = ("removed-test", "disabled")
EXPLAINED_BY = {"renamed": "переименование", "moved": "перенос", "spec": "спека", "judge": "судья"}
JUDGE_WORDS = {"covered": "покрыто", "retired": "снято спекой", "lost": "защита потеряна"}


def git(root, *args):
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, errors="replace", check=True).stdout


def changed_tests(root, base, head, test_path):
    """Тестовые файлы diff: (статус, путь в базе, путь в head); переименованный файл сравнивается со своим прошлым."""
    rows = []
    fields = iter(git(root, "diff", "--name-status", "-z", "-M", base, *([head] if head else [])).rstrip("\0").split("\0"))
    for status in filter(None, fields):
        old = next(fields)
        new = next(fields) if status[0] in "RC" else old
        if test_path.search(old) or test_path.search(new):
            rows.append((status[0], old, new))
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


def flat_body(body):
    return " ".join(" ".join(body["lines"]).split())


def added_tests(adapter, files):
    """Тесты head, чьего имени не было в базе их файла: [(файл, имя, тело)] — куда могли уйти исчезнувшие."""
    found = []
    for _, _, new, before, after in files:
        was = set(adapter.test_names(before))
        found += [(new, name, flat_body(body)) for name, body in adapter.test_bodies(after).items() if name not in was]
    return found


def successor(path, body, added):
    """Тест head с тем же телом: сначала в том же файле; найденный больше никого не объясняет."""
    same = [entry for entry in added if entry[2] == body]
    match = next((entry for entry in same if entry[0] == path), same[0] if same else None)
    if match:
        added.remove(match)
    return match[:2] if match else None


def moved(path, match):
    file, name = match
    if file == path:
        return {"by": "renamed", "why": f"переименован в «{name}»", "to": {"file": file, "name": name}}
    return {"by": "moved", "why": f"перенесён в {file}: «{name}»", "to": {"file": file, "name": name}}


def removed_file(path, before, adapter, added):
    """Удалённый файл объяснён, если каждый его тест нашёлся с тем же телом в другом файле; иначе — какие не нашлись."""
    bodies = adapter.test_bodies(before)
    found = {name: successor(path, flat_body(body), added) for name, body in bodies.items()}
    missing = [name for name, match in found.items() if not match]
    if bodies and not missing:
        targets = ", ".join(dict.fromkeys(match[0] for match in found.values()))
        return {"kind": "removed-file", "explained": {"by": "moved", "why": f"все тесты ({len(bodies)}) перенесены: {targets}"}}
    return {"kind": "removed-file", **({"missing": missing} if missing and len(missing) < len(bodies) else {})}


def file_findings(adapter, root, base, head, added, status, old, new, before, after):
    if status == "D":
        return {"file": old, "findings": [removed_file(old, before, adapter, added)]}
    bodies = adapter.test_bodies(before)
    names = set(adapter.test_names(after))
    gone = [name for name in bodies if name not in names]
    findings = []
    for name in gone:
        match = successor(new, flat_body(bodies[name]), added)
        findings.append({"kind": "removed-test", "name": name, **({"explained": moved(new, match)} if match else {})})
    was = {test["name"] for test in adapter.disabled_tests(before)}
    findings += [{"kind": "disabled", **test} for test in adapter.disabled_tests(after) if test["name"] not in was]
    inside = {line for name in gone for line in range(bodies[name]["line"], bodies[name]["line"] + len(bodies[name]["lines"]))}
    asserts = [finding for finding in removed_asserts(git(root, "diff", "-U0", "-M", base, head, "--", *dict.fromkeys((old, new))),
                                                      adapter.ASSERT_LINE) if finding["line"] not in inside]
    more = len(asserts) - ASSERT_LIMIT
    return {"file": new, "findings": findings + asserts[:ASSERT_LIMIT], **({"more": more} if more > 0 else {})}


def finding_key(path, finding):
    """Ключ находки для судьи: от файла, вида и имени теста или текста ассерта — не от номера строки."""
    subject = finding.get("name") or finding.get("text") or ""
    return hashlib.sha1(f"{path}\0{finding['kind']}\0{subject}".encode()).hexdigest()[:KEY_LENGTH]


def detect(adapter, root, base, head=None):
    head = git(root, "rev-parse", head or "HEAD").strip()
    base = git(root, "merge-base", base, head).strip()
    files = [(status, old, new, "" if status == "A" else git(root, "show", f"{base}:{old}"),
              "" if status == "D" else git(root, "show", f"{head}:{new}"))
             for status, old, new in changed_tests(root, base, head, adapter.TEST_PATH)]
    added = added_tests(adapter, files)
    items = [file_findings(adapter, root, base, head, added, *row) for row in files]
    for item in items:
        item["findings"] = [{**finding, "key": finding_key(item["file"], finding)} for finding in item["findings"]]
    return {"head": head, "base": base, "items": [item for item in items if item["findings"]]}


def scenario_ids(finding):
    return list(dict.fromkeys(approvals.SCENARIO_ID.findall(finding.get("name") or "")))


def spec_index(spec):
    """Что заменяет и снимает спека задачи, id её пунктов и риск сценариев по действующей спеке вместе с задачей."""
    if not Path(spec).is_dir():
        raise ValueError(f"{spec}: нет каталога спеки задачи")
    draft = approvals.load_draft(spec)
    closed = {}
    for item in draft["scenario"]:
        if item.get("replaces"):
            closed[item["replaces"]] = f"{item['replaces']} заменён {item['id']}"
        retired = approvals.retired_of(item)
        if retired:
            closed[item["id"]] = f"{item['id']} снят ({approvals.flat(retired.get('by'))})"
    living = (effective.items_by_id(spec) or {}).get("scenario", {})
    risk = {**{item_id: item.get("risk") for item_id, item in living.items()}, **{item.get("id"): item.get("risk") for item in draft["scenario"]}}
    own = {item.get("id") for kind in approvals.DRAFT_FILES for item in draft[kind]}
    texts = {item.get("id"): json.dumps(item, ensure_ascii=False) for kind in approvals.DRAFT_FILES for item in draft[kind]}
    return {"closed": closed, "risk": risk, "items": own | set(closed), "texts": texts}


def explain_by_spec(items, index):
    """Исчезнувший или выключенный тест объяснён, если каждый id сценария в его имени заменён или снят спекой задачи."""
    for finding in (finding for item in items for finding in item["findings"]):
        ids = scenario_ids(finding)
        if finding["kind"] in NAMED and not finding.get("explained") and ids and all(item_id in index["closed"] for item_id in ids):
            finding["explained"] = {"by": "spec", "why": "; ".join(index["closed"][item_id] for item_id in ids)}


def read_judge(path):
    data = yaml.safe_load(Path(path).read_text()) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: ожидается {{head, verdicts}}")
    verdicts = [entry for entry in data.get("verdicts") or [] if isinstance(entry, dict) and entry.get("key")]
    return str(data.get("head") or ""), {entry["key"]: entry for entry in verdicts}


def head_tests(adapter, root, head, path):
    """(имена, выключенные) тестов файла в head; файла нет — None."""
    try:
        text = git(root, "show", f"{head}:{path}")
    except subprocess.CalledProcessError:
        return None
    return adapter.test_names(text), {test["name"] for test in adapter.disabled_tests(text)}


def same_name(full, name):
    return full == name or full.endswith(f" / {name}")


def refusal(verdict, finding, path, context):
    """Почему вердикт судьи не закрывает находку; пусто — закрывает. Сомнение остаётся открытым."""
    adapter, root, head, judge_head, index = context
    by = verdict.get("by") if isinstance(verdict.get("by"), dict) else {}
    if verdict.get("verdict") == "covered":
        if not by.get("file") or not by.get("name"):
            return "не назван тест, который теперь защищает"
        tests = head_tests(adapter, root, head, by["file"])
        names = [full for full in (tests or ([], set()))[0] if same_name(full, str(by["name"]))]
        if not names:
            return f"теста «{by['name']}» нет в {by['file']}"
        if any(full in tests[1] for full in names):
            return f"тест «{by['name']}» выключен"
    elif verdict.get("verdict") == "retired":
        if index is None:
            return "без --spec пункт не проверить"
        if verdict.get("item") not in index["items"]:
            return f"{verdict.get('item')} — не пункт спеки задачи и не снятый ею"
    else:
        return f"вердикт {verdict.get('verdict')}"
    files = [path, *([by["file"]] if verdict["verdict"] == "covered" else [])]
    if not judge_head or subprocess.run(["git", "diff", "--quiet", judge_head, head, "--", *files], cwd=root, capture_output=True).returncode:
        return "устарел: файлы менялись после судьи"
    ids = scenario_ids(finding)
    if ids and index is None:
        return "без --spec риск сценария не проверить"
    high = [item_id for item_id in ids if index["risk"].get(item_id) == "high"] if ids else []
    proof = str(by["name"]) if verdict["verdict"] == "covered" else index["texts"].get(verdict.get("item"), "")
    if high and not all(re.search(rf"\b{re.escape(item_id)}\b", proof) for item_id in high):
        return f"сценарий high {', '.join(high)} — нужен тест-замена с тем же id или пункт спеки задачи, который его называет"
    return ""


def judged_why(verdict):
    by = verdict.get("by") if isinstance(verdict.get("by"), dict) else {}
    what = f"защищает «{by.get('name')}» ({by.get('file')})" if verdict["verdict"] == "covered" else f"снято пунктом {verdict.get('item')}"
    return f"судья: {what} — {approvals.flat(verdict.get('why'))}"


def apply_judge(items, verdicts, context):
    """Проверяемый вердикт закрывает находку, остальные остаются заметкой судьи на открытой."""
    for item in items:
        for finding in item["findings"]:
            verdict = verdicts.get(finding.get("key"))
            if finding.get("explained") or not verdict:
                continue
            why = refusal(verdict, finding, item["file"], context)
            if why:
                note = {"verdict": str(verdict.get("verdict")), "why": approvals.flat(verdict.get("why"))}
                finding["judge"] = {**note, **({"refused": why} if verdict.get("verdict") != "lost" else {})}
            else:
                finding["explained"] = {"by": "judge", "why": judged_why(verdict), "verdict": verdict["verdict"],
                                        **({"test": verdict["by"]} if verdict["verdict"] == "covered" else {"item": verdict.get("item")})}


def finding_text(finding):
    if finding["kind"] == "removed-file":
        missing = finding.get("missing")
        return f"файл удалён{'; не нашлись в других файлах: ' + ', '.join(f'«{name}»' for name in missing) if missing else ''}"
    if finding["kind"] == "removed-test":
        return f"удалён тест «{finding['name']}»"
    if finding["kind"] == "disabled":
        return f"выключен тест «{finding['name']}», строка {finding['line']}"
    return f"удалён ассерт, строка {finding['line']}: {finding['text']}"


def open_text(finding):
    judge = finding.get("judge")
    if not judge:
        return finding_text(finding)
    word = JUDGE_WORDS.get(judge["verdict"], judge["verdict"])
    return f"{finding_text(finding)} — судья: {word}: {judge['why']}{' (не принято: ' + judge['refused'] + ')' if judge.get('refused') else ''}"


def open_findings(item):
    return [finding for finding in item["findings"] if not finding.get("explained")]


def is_open(item):
    return bool(open_findings(item) or item.get("more"))


def item_lines(item):
    """Открытые находки файла; старый weakening.json без explained — все."""
    return [*map(open_text, open_findings(item)), *([f"и ещё удалённых ассертов: {item['more']}"] if item.get("more") else [])]


def explained_lines(item):
    return [f"{finding_text(finding)} — {finding['explained']['why']}" for finding in item["findings"] if finding.get("explained")]


def explained_block(items):
    """Объяснённое в файлах без открытых находок: «файл: находка — причина» — одним блоком без вердикта."""
    return [f"{item['file']}: {line}" for item in items if not is_open(item) for line in explained_lines(item)]


def explained_count(items):
    return sum(len(item["findings"]) - len(open_findings(item)) for item in items)


def unjudged(items):
    return sum(1 for item in items for finding in open_findings(item) if not finding.get("judge"))


def load(path):
    """Файлы с находками из weakening.json, нумерация w<n> — по этому списку."""
    return [item for item in json.loads(Path(path).read_text()).get("items", []) if item.get("findings")]


def report(result):
    items = result["items"]
    lines = [line for item in items if is_open(item) for line in [item["file"], *(f"  {text}" for text in item_lines(item))]]
    explained = [finding["explained"]["by"] for item in items for finding in item["findings"] if finding.get("explained")]
    if explained:
        parts = ", ".join(f"{word} {explained.count(by)}" for by, word in EXPLAINED_BY.items() if by in explained)
        lines.append(f"Объяснено автоматически находок: {len(explained)} ({parts})")
    if unjudged(items):
        lines.append(f"Открытых находок без вердикта судьи: {unjudged(items)}")
    return "\n".join(lines) or "Ослаблений нет"


def main(argv=None, prog=None):
    parser = argparse.ArgumentParser(prog=prog, description="Ослабленные тесты по diff: удалённые файлы и тесты, выключенные тесты, удалённые ассерты; "
                                                           "переименованное, перенесённое и снятое спекой объясняется само")
    parser.add_argument("--base", required=True, help="ревизия, от общего предка с которой берётся diff")
    parser.add_argument("--head", help="проверяемый коммит; по умолчанию HEAD")
    parser.add_argument("--spec", help="каталог спеки задачи: тест, чьи сценарии она заменила или сняла, объяснён")
    parser.add_argument("--judge", help="weakening-judge.yaml агента sayso:weakening-judge: проверяемые вердикты закрывают находки")
    parser.add_argument("--out", help="записать результат JSON в файл")
    parser.add_argument("--json", action="store_true", help="результат JSON в stdout вместо текста")
    config.add_argument(parser)
    args = parser.parse_args(argv)
    root = config.repo_root()
    try:
        adapter = adapters.load(config.load(args.config, root)["test_index"])
        index = spec_index(args.spec) if args.spec else None
        judge = read_judge(args.judge) if args.judge else None
    except (ValueError, OSError, yaml.YAMLError) as error:
        print(error, file=sys.stderr)
        return 2
    result = detect(adapter, root, args.base, args.head)
    if index is not None:
        explain_by_spec(result["items"], index)
    if judge is not None:
        apply_judge(result["items"], judge[1], (adapter, root, result["head"], judge[0], index))
    text = json.dumps(result, ensure_ascii=False, indent=1)
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(text + "\n")
    print(text if args.json else report(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
