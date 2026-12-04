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
    provisional = [(item, entry, record)
                   for item, entry, record in approvals.product_questions(draft, {entry["id"]: entry for entry in signed}, records or {})
                   if record.get("status") != "closed"]
    if not provisional:
        return None
    change = draft["change"]
    head = f"# Вопросы продукту: {change.get('task', '')} — {approvals.flat(change.get('goal'))}".rstrip(" —")
    lines = [head, ""]
    for item, entry, record in provisional:
        title = approvals.flat(item.get("title"))
        status = " (задан)" if record.get("status") == "asked" else ""
        chosen = chosen_text(item, entry) if entry else "—"
        question = approvals.flat(entry.get("question") or record.get("question"))
        lines.append(f"- **{item['id']} {title}**{status} — выбрано: {chosen}; вопрос: {question}")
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
