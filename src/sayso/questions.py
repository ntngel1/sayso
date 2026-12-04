import argparse
from pathlib import Path
import sys

import yaml

from sayso import approvals


def chosen_text(item, entry):
    if "verdict" in entry:
        return entry["verdict"]
    if entry.get("chosen") == "own":
        return f"своё: {approvals.flat(entry.get('own'))}"
    option = next((option for option in item.get("options") or [] if option.get("id") == entry.get("chosen")), None)
    return f"{entry.get('chosen')}: {approvals.flat(option.get('text'))}" if option else str(entry.get("chosen"))


def render(draft, signed, records=None):
    """Закрытые вопросы не печатаются, заданные помечены."""
    records = records or {}
    items = {item.get("id"): item for kind in approvals.DRAFT_FILES for item in draft[kind]}
    provisional = [(entry, approvals.product_record(entry, records.get(entry.get("id"), {}))) for entry in signed if entry.get("provisional")]
    provisional = [(entry, record) for entry, record in provisional if record.get("status") != "closed"]
    if not provisional:
        return None
    change = draft["change"]
    head = f"# Вопросы продукту: {change.get('task', '')} — {approvals.flat(change.get('goal'))}".rstrip(" —")
    lines = [head, ""]
    for entry, record in provisional:
        item = items.get(entry.get("id"), {})
        title = approvals.flat(item.get("title")) or "пункта нет в черновике"
        status = " (задан)" if record.get("status") == "asked" else ""
        lines.append(f"- **{entry.get('id')} {title}**{status} — выбрано: {chosen_text(item, entry)}; вопрос: {approvals.flat(entry.get('question'))}")
    return "\n".join(lines) + "\n"


def main(argv=None, prog=None):
    parser = argparse.ArgumentParser(prog=prog, description="Вопросы продукту по предварительным подписям approvals.yaml черновика")
    parser.add_argument("--draft", required=True, help="каталог черновика с approvals.yaml")
    parser.add_argument("--out", help="куда записать markdown; по умолчанию stdout")
    args = parser.parse_args(argv)
    path = Path(args.draft) / "approvals.yaml"
    signed = (yaml.safe_load(path.read_text()) or []) if path.exists() else []
    records = Path(args.draft) / approvals.PRODUCT_FILE
    by_id = {record["id"]: record for record in (yaml.safe_load(records.read_text()) or [] if records.exists() else [])}
    text = render(approvals.load_draft(args.draft), signed, by_id)
    if text is None:
        print("Предварительных подписей нет")
        return 0
    if args.out:
        Path(args.out).write_text(text)
        print(f"Вопросов: {text.count(chr(10) + '- ')}; файл {args.out}")
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
