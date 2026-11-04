import argparse
from datetime import datetime
from pathlib import Path
import statistics
import sys

from mandate import approvals, rounds

PAUSE_LIMIT = 600


def intervals(verdicts, variants):
    """Секунды на пункт: разница `at` с предыдущей по времени подписью любого пункта пакета; паузы дольше 10 минут
    отброшены — это перерыв, а не чтение карточки. Возвращает {вариант: [секунды]} и {вариант: подписано}."""
    stamped = sorted((datetime.fromisoformat(verdict["at"]), item_id) for item_id, verdict in verdicts.items()
                     if isinstance(verdict, dict) and verdict.get("at") and verdict.get("v") in ("ok", "bad"))
    seconds, signed = {}, {}
    for number, (at, item_id) in enumerate(stamped):
        variant = variants.get(item_id)
        if variant is None:
            continue
        signed[variant] = signed.get(variant, 0) + 1
        if number:
            delta = (at - stamped[number - 1][0]).total_seconds()
            if delta <= PAUSE_LIMIT:
                seconds.setdefault(variant, []).append(delta)
    return seconds, signed


def p75(values):
    return statistics.quantiles(values, n=4, method="inclusive")[2] if len(values) > 1 else values[0]


def table(seconds, signed):
    rows = ["вариант  подписано  интервалов  медиана, с  p75, с"]
    for variant in sorted(set(signed) | set(seconds)):
        values = seconds.get(variant, [])
        median = f"{statistics.median(values):.0f}" if values else "—"
        upper = f"{p75(values):.0f}" if values else "—"
        rows.append(f"{variant:<8} {signed.get(variant, 0):>9}  {len(values):>10}  {median:>10}  {upper:>6}")
    return "\n".join(rows)


def main(argv=None, prog=None):
    parser = argparse.ArgumentParser(prog=prog, description="Эксперимент читаемости: время между подписями pin-карточек по вариантам A/B")
    parser.add_argument("--inputs", required=True, help="каталог пакета task-pack с verdicts.json")
    args = parser.parse_args(argv)
    inputs = Path(args.inputs)
    variants = {item_id: item["variant"] for item_id, item in approvals.packed_items(inputs).items() if item.get("variant")}
    if not variants:
        print("В пакете нет вариантов эксперимента: собери task-pack с --experiment slots:N", file=sys.stderr)
        return 1
    seconds, signed = intervals(rounds.read_complete_json(inputs / "verdicts.json") or {}, variants)
    print(table(seconds, signed))
    return 0


if __name__ == "__main__":
    sys.exit(main())
