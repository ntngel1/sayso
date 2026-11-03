import argparse
from pathlib import Path
import sys

import yaml

HEADER = "# Из проверки ребейза"


def dump(data, indent=0):
    text = yaml.safe_dump(data, allow_unicode=True, sort_keys=False, width=1000)
    return [" " * indent + line for line in text.rstrip("\n").split("\n")]


def last_line(lines, mark):
    """Последняя содержательная строка до mark: конец узла PyYAML захватывает пустые строки и комментарии после него."""
    index = min(mark.line - 1 if mark.column == 0 else mark.line, len(lines) - 1)
    while index > 0 and (not lines[index].strip() or lines[index].lstrip().startswith("#")):
        index -= 1
    return index


def items(text):
    root = yaml.compose(text)
    return [] if root is None else root.value


def field(node, key):
    return next(((k, v) for k, v in node.value if k.value == key), None)


def item_id(node):
    found = field(node, "id")
    return found[1].value if found else None


def set_rebase(lines, node, value):
    """Поле rebase сценария пишется в тексте файла, чтобы не потерять комментарии разделов, по которым строятся потоки."""
    block = dump({"rebase": value}, node.start_mark.column)
    existing = field(node, "rebase")
    if existing:
        return [*lines[:existing[0].start_mark.line], *block, *lines[last_line(lines, existing[1].end_mark) + 1:]]
    after = last_line(lines, node.value[-1][1].end_mark) + 1
    return [*lines[:after], *block, *lines[after:]]


def mark_affected(text, affected):
    lines, missing = text.split("\n"), []
    for entry in affected:
        node = next((item for item in items("\n".join(lines)) if item_id(item) == entry["scenario"]), None)
        if node is None:
            missing.append(entry["scenario"])
            continue
        lines = set_rebase(lines, node, {"proposal": entry.get("proposal"), "why": " ".join(str(entry.get("why") or "").split())})
    return "\n".join(lines), missing


def append_items(text, new, defaults=None):
    known = {item.get("id") for item in yaml.safe_load(text) or []}
    fresh = [{**item, **{key: value for key, value in (defaults or {}).items() if key not in item}}
             for item in new if item.get("id") not in known]
    if not fresh:
        return text, 0
    body = text.rstrip("\n")
    return "\n".join([*([body, ""] if body else []), HEADER, *dump(fresh)]) + "\n", len(fresh)


def merge(draft, rebase):
    draft = Path(draft)
    scenarios, decisions = draft / "scenarios.yaml", draft / "decisions.yaml"
    scenario_text = scenarios.read_text() if scenarios.exists() else ""
    decision_text = decisions.read_text() if decisions.exists() else ""
    scenario_text, missing = mark_affected(scenario_text, rebase.get("affected") or [])
    scenario_text, added_scenarios = append_items(scenario_text, rebase.get("new_scenarios") or [])
    decision_text, added_decisions = append_items(decision_text, rebase.get("new_decisions") or [], {"raised": "rebase"})
    for text in (scenario_text, decision_text):
        yaml.safe_load(text)
    scenarios.write_text(scenario_text)
    decisions.write_text(decision_text)
    return added_scenarios, added_decisions, missing


def main(argv=None, prog=None):
    parser = argparse.ArgumentParser(prog=prog, description="Результат помощника rebase в черновик спеки: новые сценарии и развилки, пометки задетых сценариев")
    parser.add_argument("--draft", required=True, help="каталог черновика: scenarios.yaml, decisions.yaml")
    parser.add_argument("--rebase", required=True, help="rebase.yaml помощника")
    args = parser.parse_args(argv)
    rebase = yaml.safe_load(Path(args.rebase).read_text()) or {}
    added_scenarios, added_decisions, missing = merge(args.draft, rebase)
    for scenario_id in missing:
        print(f"Пропущено: {scenario_id}: такого сценария в черновике нет")
    marked = len(rebase.get("affected") or []) - len(missing)
    print(f"Добавлено сценариев: {added_scenarios}, развилок: {added_decisions}; помечено задетых сценариев: {marked}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
