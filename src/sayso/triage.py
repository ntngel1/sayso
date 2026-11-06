import argparse
import json
from pathlib import Path
import sys

CLASSES = {"equivalent": "эквивалентная", "diagnostic": "диагностическая", "runner": "сбой прогона", "real": "тест не защищает"}
NEEDS_WHY = ("equivalent", "diagnostic")


def items_of(data):
    return data.get("items", []) if isinstance(data, dict) else data


def is_debt(item):
    """Выжившая без класса или с `real` — долг; эквивалентная, диагностическая и сбой прогона разобраны."""
    return item.get("status") != "killed" and item.get("class") in (None, "real")


def class_text(item):
    if not item.get("class"):
        return ""
    return f"{CLASSES.get(item['class'], item['class'])}{': ' + item['why'] if item.get('why') else ''}"


def survivors(data):
    return [item for item in items_of(data) if item.get("status") != "killed"]


def main(argv=None, prog=None):
    parser = argparse.ArgumentParser(prog=prog, description="Класс выжившей мутации в результатах: equivalent, diagnostic, runner или real")
    parser.add_argument("--results", required=True, help="mutations.json с результатами мутаций; класс пишется в него")
    parser.add_argument("id", nargs="?", help="id мутации")
    parser.add_argument("cls", nargs="?", metavar="класс", choices=CLASSES,
                        help="equivalent — поведение не меняется, diagnostic — исход не наблюдаем тестами по замыслу, "
                             "runner — сбой прогона, real — тест не защищает")
    parser.add_argument("--why", help="почему такой класс; обязателен для equivalent и diagnostic")
    parser.add_argument("--list", action="store_true", help="выжившие с классом и why")
    args = parser.parse_args(argv)
    path = Path(args.results)
    data = json.loads(path.read_text())
    if args.list:
        for item in survivors(data):
            print(f"{item.get('id')}  {item.get('status')}  {class_text(item) or 'без класса'} — {item.get('claim', '')}")
        return 0
    if not args.id or not args.cls:
        parser.error("нужны id мутации и класс или --list")
    if args.cls in NEEDS_WHY and not (args.why or "").strip():
        print(f"triage: для {args.cls} нужен --why", file=sys.stderr)
        return 2
    item = next((item for item in items_of(data) if item.get("id") == args.id), None)
    if item is None:
        print(f"triage: мутации {args.id} нет в {path}", file=sys.stderr)
        return 2
    if item.get("status") == "killed":
        print(f"triage: мутация {args.id} поймана тестами, класс ей не нужен", file=sys.stderr)
        return 2
    item["class"] = args.cls
    if (args.why or "").strip():
        item["why"] = args.why.strip()
    else:
        item.pop("why", None)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1))
    print(f"{args.id}: {class_text(item)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
