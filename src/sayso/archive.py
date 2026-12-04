import argparse
from pathlib import Path
import shutil
import subprocess
import sys

import yaml

from sayso import approvals, config, effective, files

KINDS = ("scenario", "decision", "assumption")
MANDATORY_DIMENSIONS = [
    ("класс ответа внешней системы", ["явный отказ", "недоступна", "неизвестный ответ"]),
    ("сбой инфраструктуры после необратимого шага", ["Mongo", "Redis", "сервис пользователей", "блокировка"]),
    ("пустые данные", ["нет email", "нет RRN", "нет дедлайна", "нет сеанса"]),
    ("порядок проверок", ["403 раньше 404", "404 раньше 403"]),
]
DECISION_FIELDS = ("chosen", "chosen_via", "own", "note", "provisional", "question")
REPLACES = {"scenario": "replaces", "decision": "supersedes"}


def read_list(path):
    return (yaml.safe_load(path.read_text()) or []) if path.exists() else []


def dump(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False, width=1000))


def stamp(entry):
    return {"by": entry.get("by"), "at": entry.get("at"), "hash": entry.get("hash")}


def decision_signed(decision, entry):
    """Подпись развилки сворачивается внутрь пункта: approvals.yaml удаляется вместе с папкой изменения."""
    folded = {key: entry[key] for key in DECISION_FIELDS if key in entry}
    if "verdict" in entry and "chosen" not in entry:
        folded["verdict"] = entry["verdict"]
    return {**decision, **folded, "signed": stamp(entry)}


def plan(spec_dir, capability, amendments):
    """Что куда уходит: {capability: {kind: [пункты]}}, отброшенное с причиной и долг решений.
    Без долга архивировать можно; guard после мержа исчезает, сценарии выпавших ветвей и отклонённые не архивируются."""
    draft = approvals.load_draft(spec_dir)
    signed = {entry.get("id"): entry for entry in read_list(Path(spec_dir) / "approvals.yaml")}
    since = draft["change"].get("task") or Path(spec_dir).name
    states = approvals.branch_states(draft, signed, approvals.exclusive_pairs(draft["scenario"]))
    targets, dropped, debt = {}, [], []

    def add(item, kind, archived):
        targets.setdefault(amendments.get(item.get("amendment"), capability), {name: [] for name in KINDS})[kind].append(archived)

    for scenario in draft["scenario"]:
        entry, state = approvals.current_signature(signed, "scenario", scenario), states.get(scenario["id"], ("", ""))
        if scenario.get("kind") == "guard":
            dropped.append((scenario["id"], "guard: после мержа не нужен"))
        elif state[0] == "dropped":
            dropped.append((scenario["id"], state[1]))
        elif entry is None:
            debt.append(f"{scenario['id']}: сценарий без действующей подписи" + (f" ({state[1]})" if state[1] else ""))
        elif entry.get("verdict") == "rejected":
            dropped.append((scenario["id"], "отклонён владельцем"))
        else:
            add(scenario, "scenario", {**scenario, "since": since, "signed": stamp(entry)})
    for decision in draft["decision"]:
        entry = approvals.current_signature(signed, "decision", decision)
        if entry:
            add(decision, "decision", {**decision_signed(decision, entry), "since": since})
        elif decision.get("superseded_by"):
            add(decision, "decision", {**decision, "since": since})
        else:
            debt.append(f"{decision['id']}: открытая развилка")
    for assumption in draft["assumption"]:
        entry = approvals.current_signature(signed, "assumption", assumption)
        if entry is None:
            debt.append(f"{assumption['id']}: допущение без действующей подписи")
        elif approvals.assumption_debt(assumption, entry):
            debt.append(f"{assumption['id']}: допущение high не проверено, риск не принят")
        else:
            risk = {"accept_risk": True, "note": entry.get("note")} if entry.get("accept_risk") else {}
            add(assumption, "assumption", {**assumption, "since": since, "signed": {**stamp(entry), "verdict": entry.get("verdict"), **risk}})
    return targets, dropped, debt


def merge_items(existing, new):
    """Пункты с теми же id заменяются, порядок — прежний, новые в конце."""
    by_id = {item["id"]: item for item in [*existing, *new]}
    return [by_id[item_id] for item_id in dict.fromkeys([*[item["id"] for item in existing], *[item["id"] for item in new]])]


def replaced_ids(targets):
    return {item[field] for new in targets.values() for kind, field in REPLACES.items() for item in new[kind] if item.get(field)}


def holders(root, targets, written):
    """Capability вне изменения, где лежат замещаемые: в них меняется только `superseded_by`, матрица не трогается."""
    wanted, found = replaced_ids(targets), {}
    for folder in sorted(path for path in root.iterdir() if path.is_dir() and path.name != "changes" and path.name not in written):
        files = {kind: read_list(folder / approvals.DRAFT_FILES[kind]) for kind in REPLACES if (folder / approvals.DRAFT_FILES[kind]).exists()}
        if any(item.get("id") in wanted for items in files.values() for item in items):
            found[folder.name] = files
    return found


def apply_supersedes(written, targets, warnings):
    """У замещённого — через `replaces` у сценария и `supersedes` у решения — появляется `superseded_by`, в какой бы capability
    он ни лежал: поправка может увести новый пункт в другую. Живой тест у замещённого сценария противоречит новому — предупреждение."""
    for kind, field in REPLACES.items():
        places = {item["id"]: (files[kind], number) for files in written.values() for number, item in enumerate(files.get(kind, []))}
        for item in (item for new in targets.values() for item in new[kind] if item.get(field)):
            old_id = item[field]
            if old_id not in places:
                warnings.append(f"{item['id']}: замещаемого {old_id} нет ни в capability, ни в изменении")
                continue
            items, number = places[old_id]
            if items[number].get("superseded_by") not in (None, "", item["id"]):
                warnings.append(f"{old_id} уже замещён {items[number]['superseded_by']}: другая задача переписала его раньше, "
                                f"{item['id']} перезаписал superseded_by — замещай {items[number]['superseded_by']} или открой развилку")
            items[number] = {**items[number], "superseded_by": item["id"]}
            if kind == "scenario" and items[number].get("tests"):
                warnings.append(f"{old_id}: замещён {item['id']}, а тесты у него остались: {len(items[number]['tests'])}")


def cell_name(cell):
    parts = []
    for key, value in cell.items():
        if key not in ("scenario", "reason"):
            parts.append(f"{key}={'/'.join(map(str, value)) if isinstance(value, list) else value}")
    return " × ".join(parts)


def normalize_matrix(data):
    """Черновики пишут матрицу по-разному: измерения списком или словарём, ячейки строкой или набором измерений.
    Итог один: `dimensions: [{name, values}]`, `cells: [{cell, scenarios | na, note?}]`."""
    raw = data.get("dimensions") or []
    pairs = raw.items() if isinstance(raw, dict) else [(item.get("name"), item.get("values")) for item in raw]
    dimensions = [{"name": name, "values": list(values or [])} for name, values in pairs]
    cells = []
    for cell in data.get("cells") or []:
        if "cell" in cell:
            name, na, scenarios, note = cell["cell"], cell.get("na"), cell.get("scenarios"), cell.get("note")
        else:
            name, scenario = cell_name(cell), cell.get("scenario")
            na = (cell.get("reason") or "n/a") if scenario == "n/a" else None
            scenarios = None if na else scenario if isinstance(scenario, list) else [scenario]
            note = None if na else cell.get("reason")
        cells.append({"cell": name, **({"na": na} if na else {"scenarios": list(scenarios or [])}), **({"note": note} if note else {})})
    cells += [{"cell": row["cell"], "na": row.get("reason") or "n/a"} for row in data.get("candidate_na") or []]
    return {"dimensions": dimensions, "cells": cells}


def merge_matrix(existing, *others):
    """Измерения сливаются по имени (значения без повторов), ячейки — по названию; обязательные измерения дописываются."""
    dimensions, cells = {}, {}
    for matrix in (existing, *others):
        for dimension in matrix.get("dimensions") or []:
            values = dimensions.setdefault(dimension["name"], [])
            values += [value for value in dimension.get("values") or [] if value not in values]
        for cell in matrix.get("cells") or []:
            cells[cell["cell"]] = cell
    for name, values in MANDATORY_DIMENSIONS:
        dimensions.setdefault(name, list(values))
    return {"dimensions": [{"name": name, "values": values} for name, values in dimensions.items()], "cells": list(cells.values())}


def matrix_candidates(paths, capability):
    by_capability = {}
    for path in paths:
        data = yaml.safe_load(Path(path).read_text()) or {}
        by_capability.setdefault(data.get("capability") or capability, []).append(normalize_matrix(data))
    return by_capability


def task_files(spec_dir, capability, targets, warnings):
    """Все файлы задачи — в capability по умолчанию и в каждую capability поправок: какой пункт какой файл задел, не угадать.
    Берутся так же, как при чтении действующей спеки, чтобы сжатие не меняло прочитанного."""
    paths = files.read(spec_dir)
    if paths is None:
        try:
            paths = effective.commit_files(spec_dir)
        except (OSError, ValueError, subprocess.CalledProcessError) as error:
            warnings.append(f"в папке задачи нет files.yaml, а файлы её коммитов не собраны — files.yaml capability не пополняется: "
                            f"{(getattr(error, 'stderr', None) or str(error)).strip()}")
            return {}
        print(f"files.yaml: в папке задачи нет, файлы коммитов, трогавших её: {len(paths)}")
    names = list(dict.fromkeys([capability, *targets]))
    print(f"files.yaml: файлов задачи {len(paths)} → {', '.join(names)}")
    return {name: paths for name in names}


def compress(spec_dir, capability=None, amendment_overrides=None, candidate_paths=(), dry_run=False, keep=False):
    """Сжать одну задачу; вернуть причину отказа или None."""
    change = effective.read_change(spec_dir)
    mark = approvals.abandoned(change)
    if mark:
        print(f"Архивировать нельзя, изменение брошено {mark['at']}, {mark['by']}: {mark['reason']}")
        return "брошена"
    root = spec_dir.parent.parent
    default = capability or effective.capability_of(change, spec_dir)
    if not capability and not change.get("capability"):
        print(f"capability нет ни в change.yaml, ни в --capability — берётся имя задачи: {default}")
    amendments = {**effective.amendment_capabilities(change), **(amendment_overrides or {})}
    targets, dropped, debt = plan(spec_dir, default, amendments)
    if debt:
        print(f"Архивировать нельзя, долг решений ({len(debt)}):")
        for line in debt:
            print(f"  {line}")
        return f"долг решений: {len(debt)}"
    candidates = matrix_candidates(candidate_paths, default)
    warnings, written = [], {}
    for name in dict.fromkeys([*targets, *candidates]):
        folder, new = root / name, targets.get(name, {kind: [] for kind in KINDS})
        content = {kind: merge_items(read_list(folder / approvals.DRAFT_FILES[kind]), new[kind]) for kind in KINDS}
        matrix_path = folder / "matrix.yaml"
        existing = (yaml.safe_load(matrix_path.read_text()) or {}) if matrix_path.exists() else {}
        content["matrix"] = merge_matrix(existing, *candidates.get(name, []))
        written[name] = content
        print(f"{name}{'' if folder.exists() else ' (новая)'}: сценариев {len(new['scenario'])}, решений {len(new['decision'])}, "
              f"допущений {len(new['assumption'])}; в capability после слияния {len(content['scenario'])}/{len(content['decision'])}/{len(content['assumption'])}; "
              f"матрица: измерений {len(content['matrix']['dimensions'])}, ячеек {len(content['matrix']['cells'])}")
    for name, content in holders(root, targets, written).items():
        written[name] = content
        print(f"{name}: только superseded_by у замещённых")
    apply_supersedes(written, targets, warnings)
    owned = task_files(spec_dir, default, targets, warnings)
    for item_id, reason in dropped:
        print(f"Не архивируется: {item_id} — {reason}")
    for line in warnings:
        print(f"Предупреждение: {line}")
    if dry_run:
        print("Ничего не записано (--dry-run)")
        return None
    write(root, written, owned)
    if not keep:
        shutil.rmtree(spec_dir)
        print(f"Папка изменения удалена: {spec_dir}")
    return None


def write(root, written, owned):
    for name, content in written.items():
        for kind in (kind for kind in KINDS if kind in content):
            dump(root / name / approvals.DRAFT_FILES[kind], content[kind])
        if "matrix" in content:
            dump(root / name / "matrix.yaml", content["matrix"])
    for name, paths in owned.items():
        files.write(root / name, [*(files.read(root / name) or []), *paths])


def compress_merged(spec_root, dry_run, keep):
    """Уборка: все влитые задачи по имени папки; задача с отказом пропускается, остальные сжимаются."""
    try:
        root = Path(spec_root) if spec_root else config.repo_root() / "spec"
        found = effective.landed(root)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"archive --merged: {(getattr(error, 'stderr', None) or str(error)).strip()}", file=sys.stderr)
        return 1
    done, skipped = [], []
    for folder, _ in found:
        print(f"— {folder.name}")
        reason = compress(folder, dry_run=dry_run, keep=keep)
        if reason:
            skipped.append(f"{folder.name} ({reason})")
        else:
            done.append(folder.name)
    print(f"Сжато {len(done)}{': ' + ', '.join(done) if done else ''}; пропущено {len(skipped)}{': ' + ', '.join(skipped) if skipped else ''}"
          f"{' (--dry-run)' if dry_run else ''}")
    return 0 if done or not skipped else 1


def main(argv=None, prog=None):
    parser = argparse.ArgumentParser(prog=prog, description="Необязательное сжатие влитых задач: подписанное — в spec/<capability>/, папка изменения удаляется; "
                                                          "действующая спека от этого не меняется")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--spec", help="каталог изменения spec/changes/KO-<n>")
    target.add_argument("--merged", action="store_true", help="все влитые задачи разом: папки, чей change.yaml есть в основной ветке, кроме брошенных")
    parser.add_argument("--spec-root", help="корень спеки для --merged; по умолчанию spec в корне текущего репозитория")
    parser.add_argument("--capability", help="переопределить capability из change.yaml; без обоих — имя задачи строчными")
    parser.add_argument("--amendment-capability", action="append", default=[], help="AM-…=capability: переопределить capability поправки из change.yaml; можно несколько раз")
    parser.add_argument("--matrix-candidate", action="append", default=[], help="matrix-candidate.yaml черновика; можно несколько раз")
    parser.add_argument("--dry-run", action="store_true", help="напечатать, что куда уйдёт, ничего не записывая")
    parser.add_argument("--keep", action="store_true", help="не удалять папку изменения")
    args = parser.parse_args(argv)
    if args.merged:
        if args.capability or args.amendment_capability or args.matrix_candidate:
            parser.error("--capability, --amendment-capability и --matrix-candidate — только с --spec")
        return compress_merged(args.spec_root, args.dry_run, args.keep)
    if args.spec_root:
        parser.error("--spec-root — только с --merged")
    spec_dir = Path(args.spec).resolve()
    if spec_dir.parent.name != "changes":
        print(f"{spec_dir}: ожидается spec/changes/<задача>", file=sys.stderr)
        return 1
    overrides = dict(part.split("=", 1) for part in args.amendment_capability)
    return 1 if compress(spec_dir, args.capability, overrides, args.matrix_candidate, args.dry_run, args.keep) else 0


if __name__ == "__main__":
    sys.exit(main())
