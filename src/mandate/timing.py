import argparse
from datetime import datetime
from pathlib import Path
import statistics
import sys

from mandate import approvals, rounds

PAUSE_LIMIT = 600


def intervals(verdicts, variants):
    """Секунды на пункт: разница `at` с предыдущей по времени подписью любого пункта пакета; паузы дольше 10 минут
    отброшены — это перерыв, а не чтение карточки. `variants` — {id: группа}: вариант эксперимента или тип пункта.
    Возвращает {группа: [секунды]} и {группа: подписано}."""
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


KINDS = ("S", "D", "A", "pin", "verify")


def item_kind(item_id):
    for prefix in (approvals.PIN_PREFIX, approvals.VERIFY_PREFIX):
        if item_id.startswith(prefix):
            return prefix[:-1]
    return item_id[0] if item_id[:2] in ("S-", "D-", "A-") else None


def table(seconds, signed, title="вариант", order=None):
    rows = [f"{title:<8} подписано  интервалов  медиана, с  p75, с"]
    for key in order or sorted(set(signed) | set(seconds)):
        if key not in signed and key not in seconds:
            continue
        values = seconds.get(key, [])
        median = f"{statistics.median(values):.0f}" if values else "—"
        upper = f"{p75(values):.0f}" if values else "—"
        rows.append(f"{key:<8} {signed.get(key, 0):>9}  {len(values):>10}  {median:>10}  {upper:>6}")
    return "\n".join(rows)


def fatigue(verdicts):
    """Время на карточку по типам пунктов для любого пакета, число переподписей (пунктов с history) и активные минуты."""
    kinds = {item_id: item_kind(item_id) for item_id in verdicts if item_kind(item_id)}
    seconds, signed = intervals(verdicts, kinds)
    resigned = sum(1 for verdict in verdicts.values() if isinstance(verdict, dict) and verdict.get("history"))
    active = sum(value for values in seconds.values() for value in values) / 60
    return "\n".join([table(seconds, signed, "тип", KINDS), f"Переподписей (пунктов с историей): {resigned}", f"Активно: {active:.0f} мин"])


def main(argv=None, prog=None):
    parser = argparse.ArgumentParser(prog=prog, description="Время между подписями по типам пунктов; при эксперименте — ещё по вариантам A/B")
    parser.add_argument("--inputs", required=True, help="каталог пакета с verdicts.json")
    args = parser.parse_args(argv)
    inputs = Path(args.inputs)
    verdicts = rounds.read_complete_json(inputs / "verdicts.json") or {}
    print(fatigue(verdicts))
    variants = {item_id: item["variant"] for item_id, item in approvals.packed_items(inputs).items() if item.get("variant")}
    if variants:
        print()
        print(table(*intervals(verdicts, variants)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
