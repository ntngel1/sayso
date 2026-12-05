import argparse
from difflib import SequenceMatcher
import json
from pathlib import Path
import re
import subprocess
import sys

import yaml

from sayso import adapters, approvals, archive, config, draft_pack, effective, gate, pin_pack, pins, rounds, task_pack

DEFAULT_TEST_PATH = re.compile(r"(^|/)tests?/")
CODE_REF = re.compile(r"^(.+?)(?::(\d+)(?:-(\d+))?)?$")
REPO_PREFIX = re.compile(r"^([A-Za-z][\w.-]*):(?=\D)(.+)$")
LEVELS = {"route-test", "unit-test", "live-smoke", "none", "assumption"}
TESTED_LEVELS = {"route-test", "unit-test"}
RISKS = {"high", "medium", "low"}
ASSUMPTION_STATUSES = {"confirmed", "contradicted", "unverified"}
SOURCES = {"owner", "docs", "agent"}
MUTATION_STATUSES = {"killed", "survived", "broken", "no-tests"}
TITLE_LIMIT = 60
COST_ONLY = re.compile(r"^(без (изменени[йя]|правок)\b[^.;]*|(код|контракт\w*|модель\w*|схем\w*|api)[^.;]{0,30} не (меня|прав|трога)\w*[^.;]*|ничего не меня\w*[^.;]*)\.?$", re.IGNORECASE)
VARIANT_MENTION = re.compile(r"(D-\d+-\d+)(?:\s*=\s*|\s+)\(?[a-z]\)?(?![\w-])|вариант\w*\s+\(?[a-z]\)?\s+(?:(?:развилки|по|в)\s+)?(D-\d+-\d+)")
MENTION_FIELDS = ("summary", "claim", "given", "when", "then")
PACK_FILES = ["tour.json", "claims.json", "assumptions.json", "decisions.json", "tests.json", "mutations.json"]


def git(root, *args):
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True).stdout


def read_items(path):
    """Файл пакета: {"head": sha, "items": [...]} или устаревший голый список без привязки к коммиту."""
    path = Path(path)
    if not path.exists():
        return None, None
    data = json.loads(path.read_text())
    if isinstance(data, list):
        return None, data
    return data.get("head"), data.get("items", [])


def flow_files(flow):
    """Файлы потока: новый формат — flows[].files (путь или путь:строки), старый — flows[].steps[].files."""
    refs = [entry if isinstance(entry, str) else (f"{entry['path']}:{entry['lines']}" if entry.get("lines") else entry["path"])
            for entry in flow.get("files", [])]
    for step in flow.get("steps", []):
        refs += [f"{file['path']}:{file['lines']}" if file.get("lines") else file["path"] for file in step.get("files", [])]
    return refs


def read_tour(path):
    path = Path(path)
    if not path.exists():
        return None, None
    data = json.loads(path.read_text())
    return data.get("head"), data


class Report:
    def __init__(self):
        self.found = {"errors": [], "warnings": []}

    def error(self, where, message):
        self.found["errors"].append({"where": where, "message": message})

    def warn(self, where, message):
        self.found["warnings"].append({"where": where, "message": message})

    @property
    def errors(self):
        return [f"{entry['where']}: {entry['message']}" for entry in self.found["errors"]]

    @property
    def warnings(self):
        return [f"{entry['where']}: {entry['message']}" for entry in self.found["warnings"]]

    def json(self):
        return json.dumps(self.found, ensure_ascii=False, indent=1)

    def text(self, clean="Пакет в порядке"):
        lines = []
        if self.errors:
            lines += [f"Ошибки ({len(self.errors)}):", *[f"  {line}" for line in self.errors]]
        if self.warnings:
            lines += [f"Предупреждения ({len(self.warnings)}):", *[f"  {line}" for line in self.warnings]]
        return "\n".join(lines) or clean


class Tree:
    """`extras` — деревья соседних репозиториев по префиксу ссылки `префикс:путь`; ссылки с другим префиксом
    копятся в `foreign`. У соседа (`prefix`) ненайденное копится в `missing`: чужой репозиторий — слабая проверка,
    в конце по одному предупреждению на префикс."""

    def __init__(self, root, head, extras=None, prefix=None):
        self.root, self.head, self.lengths, self.extras, self.prefix = root, head, {}, extras or {}, prefix
        self.foreign, self.missing = {}, []

    def report_foreign(self, report):
        for prefix, places in self.foreign.items():
            report.warn(places[0], f"ссылка на чужой репозиторий без worktree: {prefix} (ссылок {len(places)}); "
                                   f"передай его в task-pack через --repo-extra {prefix}=<путь>[@sha]")
        for prefix, tree in self.extras.items():
            if tree.missing:
                where, ref = tree.missing[0]
                report.warn(where, f"нет в соседнем репозитории {prefix} на {tree.head[:9]}: ссылок {len(tree.missing)}, первая {prefix}:{ref}")

    def length(self, path):
        if path not in self.lengths:
            try:
                self.lengths[path] = git(self.root, "show", f"{self.head}:{path}").count("\n") + 1
            except subprocess.CalledProcessError:
                self.lengths[path] = None
        return self.lengths[path]

    def check_ref(self, report, where, ref):
        prefixed = REPO_PREFIX.match(str(ref))
        if prefixed and prefixed.group(1) in self.extras:
            return f"{prefixed.group(1)}:{self.extras[prefixed.group(1)].check_ref(report, where, prefixed.group(2))}"
        if prefixed and self.length(CODE_REF.match(str(ref)).group(1)) is None:
            self.foreign.setdefault(prefixed.group(1), []).append(where)
            return str(ref)
        match = CODE_REF.match(str(ref))
        path, first, last = match.group(1), match.group(2), match.group(3)
        length = self.length(path)
        broken = length is None or (first and int(last or first) > length)
        if broken and self.prefix:
            self.missing.append((where, ref))
        elif length is None:
            report.error(where, f"{path} нет в проверяемом коммите")
        elif broken:
            report.error(where, f"{ref}: в файле всего {length} строк")
        return path


def require(report, where, item, fields):
    missing = [field for field in fields if item.get(field) in (None, "", [])]
    if missing:
        report.error(where, f"нет полей {', '.join(missing)}")


def check_title(report, where, item):
    title = item.get("title")
    if not title:
        report.error(where, "нет короткого названия title")
    elif len(title) > TITLE_LIMIT:
        report.warn(where, f"название длиннее {TITLE_LIMIT} символов: «{title}»")


def test_matcher(tests):
    by_spec = {}
    for spec in tests or []:
        by_spec.setdefault(spec.get("spec"), []).extend(spec.get("tests", []))

    def matches(ref):
        spec, _, name = str(ref).partition(":")
        candidates = by_spec.get(spec.strip())
        if candidates is None:
            return f"спека {spec.strip()} нет в индексе тестов"
        name = name.strip()
        if not any(name == test["name"] or name in f"{test.get('group', '')} {test['name']}" or test["name"] in name for test in candidates):
            return f"в {spec.strip()} нет теста «{name}»"
        return None

    return matches


def check_branch(report, where, claim, ids, decisions, files=("claims.json", "decisions.json")):
    """Ветви сценария: `requires` и `rule` — на существующую развилку и вариант, `exclusive_with` — на сценарий;
    подписанный сценарий выпавшей ветви — предупреждение: подпись могла быть до выбора развилки. `files` — где лежат сценарии и развилки."""
    scenarios, forks = files
    requires = claim.get("requires") or {}
    if requires:
        decision = decisions.get(requires.get("decision"))
        if decision is None:
            report.error(where, f"requires: развилки {requires.get('decision')} нет в {forks}")
        elif requires.get("option") not in {option.get("id") for option in decision.get("options") or []}:
            report.error(where, f"requires: в {requires.get('decision')} нет варианта {requires.get('option')!r}")
    if claim.get("rule") and claim["rule"] not in decisions:
        report.error(where, f"rule: развилки {claim['rule']} нет в {forks}")
    for other in claim.get("exclusive_with") or []:
        if ids.get(other) != scenarios:
            report.error(where, f"exclusive_with: сценария {other} нет в {scenarios}")
    if claim.get("queue_state") == "dropped" and claim.get("readonly"):
        report.warn(where, f"подписан сценарий выпавшей ветви ({claim.get('queue_reason')}): подпись была до выбора развилки, сценарий вне ветви и не проверяется")


def variant_mentions(claim):
    text = " ".join(approvals.flat(claim.get(field)) for field in MENTION_FIELDS)
    return list(dict.fromkeys(match.group(1) or match.group(2) for match in VARIANT_MENTION.finditer(text)))


def check_variant_mentions(report, where, claim, decisions, signed_known=True):
    """Буква варианта в тексте сценария: развилка должна быть в зависимостях, а вариант — выбран.
    Развилки чужих задач не проверяются: зависимость от них не объявить. Нерешённая развилка из `requires` не предупреждается:
    сценарий и так ждёт выбора. `signed_known` — в decisions есть подписи (пакет), у черновика YAML их нет."""
    declared = {(claim.get("requires") or {}).get("decision"), claim.get("rule"), *(claim.get("decisions") or [])}
    for decision_id in variant_mentions(claim):
        decision = decisions.get(decision_id)
        if decision is None:
            continue
        if decision_id not in declared:
            report.warn(where, f"упоминает развилку {decision_id} с вариантом, но не зависит от неё (requires/decisions): объяви зависимость или перепиши словами")
        if signed_known and decision_id != (claim.get("requires") or {}).get("decision") and (decision.get("queue") or not (decision.get("signed") or decision.get("chosen_text"))):
            report.warn(where, f"ссылается на вариант нерешённой развилки {decision_id}")


def pin_meta(inputs):
    """Пакет pin-pack узнаётся по pin.json: в нём каталог спеки, где лежит pins.yaml."""
    path = Path(inputs) / "pin.json"
    return json.loads(path.read_text()) if path.exists() else None


def validate(root, inputs, base, head, test_path=DEFAULT_TEST_PATH, draft=False):
    """draft — пакет из черновика спеки до кода: diff и тестов ещё нет, ссылки на код необязательны.
    Пакеты pin-pack и task-pack проверяются так же, без diff, плюс подписи pins.yaml."""
    report = Report()
    inputs = Path(inputs)
    pin = pin_meta(inputs) or approvals.task_meta(inputs)
    draft = draft or pin is not None
    head = git(root, "rev-parse", head).strip()
    tree = Tree(root, head, extra_trees(report, (pin or {}).get("repo_extra") or {}))

    loaded = {}
    for name in PACK_FILES:
        file_head, content = read_tour(inputs / name) if name == "tour.json" else read_items(inputs / name)
        if content is None:
            if name in ("tour.json", "claims.json"):
                report.error(name, "файла нет")
            continue
        loaded[name] = content
        if not file_head:
            report.error(name, "нет поля head — непонятно, по какому коммиту сделан файл")
            continue
        try:
            resolved = git(root, "rev-parse", file_head).strip()
        except subprocess.CalledProcessError:
            resolved = None
        if resolved != head:
            report.error(name, f"сделан по {file_head[:9]}, а проверяется {head[:9]}")
        raw = json.loads((inputs / name).read_text())
        if isinstance(raw, dict) and raw.get("dirty"):
            report.warn(name, "сделан по рабочему дереву с незакоммиченными правками")

    tour = loaded.get("tour.json") or {}
    claims = loaded.get("claims.json") or []
    assumptions = loaded.get("assumptions.json") or []
    decisions = loaded.get("decisions.json") or []
    mutations = loaded.get("mutations.json") or []

    ids = {}
    for kind, items in (("claims.json", claims), ("assumptions.json", assumptions), ("decisions.json", decisions), ("mutations.json", mutations)):
        for item in items:
            item_id = item.get("id")
            if not item_id:
                report.error(kind, "пункт без id")
            elif item_id in ids:
                report.error(kind, f"id {item_id} уже есть в {ids[item_id]}")
            else:
                ids[item_id] = kind

    changed = [] if draft else [path for path in git(root, "diff", "--name-only", git(root, "merge-base", base, head).strip(), head).split()
                                if not test_path.search(path)]
    flow_ids = {flow.get("id") for flow in tour.get("flows", [])}
    covered, step_claims = set(), set()
    uses_steps = any(flow.get("steps") for flow in tour.get("flows", []))
    for flow in tour.get("flows", []):
        for ref in flow_files(flow):
            covered.add(tree.check_ref(report, f"tour.json:{flow.get('id')}", ref))
        for number, step in enumerate(flow.get("steps", []), 1):
            where = f"tour.json:{flow.get('id')} шаг {number}"
            for claim_id in step.get("claims", []):
                step_claims.add(claim_id)
                if ids.get(claim_id) != "claims.json":
                    report.error(where, f"утверждения {claim_id} нет в claims.json")
    covered |= {path for group in tour.get("mechanical", []) for path in group.get("files", [])}
    declared = set(tour.get("uncovered", []))
    for path in changed:
        if path not in covered and path not in declared:
            report.error("tour.json", f"{path} изменён, но не попал ни в поток, ни в механику")
    for path in declared:
        report.warn("tour.json", f"{path} картограф сам отметил как непокрытый")

    matches = test_matcher(loaded.get("tests.json"))
    decision_by_id = {decision.get("id"): decision for decision in decisions}
    for claim in claims:
        where = f"claims.json:{claim.get('id')}"
        require(report, where, claim, ["claim", "flow", "evidence", "risk", *([] if draft else ["code"])])
        check_title(report, where, claim)
        if claim.get("flow") and claim["flow"] not in flow_ids:
            report.error(where, f"потока {claim['flow']} нет в tour.json")
        if claim.get("risk") and claim["risk"] not in RISKS:
            report.error(where, f"риск {claim['risk']!r}")
        evidence = claim.get("evidence") or {}
        level = evidence.get("level")
        if level not in LEVELS:
            report.error(where, f"уровень доказательства {level!r}")
        if level in TESTED_LEVELS:
            if not evidence.get("refs"):
                report.error(where, f"уровень {level}, но не назван ни один тест")
            for ref in [] if draft else evidence.get("refs", []):
                problem = matches(ref)
                if problem:
                    report.error(where, problem)
            if evidence.get("checked") is False:
                report.warn(where, "тест подобран по названию, тело не открывали")
        for linked in claim.get("assumptions", []):
            if ids.get(linked) != "assumptions.json":
                report.error(where, f"допущения {linked} нет в assumptions.json")
        for ref in claim.get("code", []):
            tree.check_ref(report, where, ref)
        if uses_steps and claim.get("id") and claim["id"] not in step_claims:
            report.warn(where, "не упомянуто ни в одном шаге потоков")
        check_branch(report, where, claim, ids, decision_by_id)
        if not claim.get("scenario"):
            check_variant_mentions(report, where, claim, decision_by_id)
        if moved_to_problem(claim.get("retired")):
            report.warn(where, moved_to_problem(claim["retired"]))

    for assumption in assumptions:
        where = f"assumptions.json:{assumption.get('id')}"
        require(report, where, assumption, ["assumption", "system", "status", "severity", *([] if draft else ["code"])])
        check_title(report, where, assumption)
        check_verification_plan(report, where, assumption)
        if assumption.get("status") not in ASSUMPTION_STATUSES:
            report.error(where, f"статус {assumption.get('status')!r}")
        if assumption.get("severity") not in RISKS:
            report.error(where, f"важность {assumption.get('severity')!r}")
        for ref in assumption.get("code", []):
            tree.check_ref(report, where, ref)
        if moved_to_problem(assumption.get("retired")):
            report.warn(where, moved_to_problem(assumption["retired"]))

    for decision in decisions:
        where = f"decisions.json:{decision.get('id')}"
        require(report, where, decision, ["decision", "source", *([] if draft else ["code"])])
        check_title(report, where, decision)
        if decision.get("source") not in SOURCES:
            report.error(where, f"источник {decision.get('source')!r}")
        if decision.get("source") == "owner" and not decision.get("source_ref"):
            report.error(where, "«решил владелец» без ссылки на его слова (source_ref)")
        implemented = decision.get("implemented")
        if implemented and decision.get("raised") != "implementation":
            report.warn(where, f"implemented задан при raised: {decision.get('raised')}, а поле — только для развилок исполнителя")
        if implemented and implemented not in {option.get("id") for option in decision.get("options") or []}:
            report.warn(where, f"реализованного варианта {implemented} среди вариантов нет")
        for linked in decision.get("claims", []):
            if ids.get(linked) != "claims.json":
                report.error(where, f"утверждения {linked} нет в claims.json")
        for option in decision.get("options") or []:
            for linked in option.get("rewrites") or []:
                if ids.get(linked) != "claims.json":
                    report.error(where, f"rewrites варианта {option.get('id')}: утверждения {linked} нет в claims.json")
        for linked in decision.get("assumptions", []):
            if ids.get(linked) != "assumptions.json":
                report.error(where, f"допущения {linked} нет в assumptions.json")
        for ref in decision.get("code", []):
            tree.check_ref(report, where, ref)

    for mutation in mutations:
        where = f"mutations.json:{mutation.get('id')}"
        if mutation.get("status") not in MUTATION_STATUSES:
            report.error(where, f"статус {mutation.get('status')!r}")
        if not mutation.get("claims"):
            report.warn(where, "не связана ни с одним утверждением (поле claims)")
        for linked in mutation.get("claims", []):
            if ids.get(linked) != "claims.json":
                report.error(where, f"утверждения {linked} нет в claims.json")
        tree.check_ref(report, where, mutation.get("file", ""))

    if pin:
        pins.check(report, [claim for claim in claims if "pin" in claim], Path(pin["spec"]) / pins.PINS_FILE)
    scope = rounds.pack_scope(inputs) if draft else None
    if scope and scope.get("amendments"):
        check_amendments(report, [entry.get("text") for entry in scope.get("non_goals") or []], scope["amendments"], inputs)
    tree.report_foreign(report)
    return report


def extra_trees(report, repos):
    """Соседние worktree из task.json: `путь@sha` — проверка в этом коммите (база соседа до изменения), иначе в его HEAD."""
    trees = {}
    for prefix, (path, sha) in task_pack.repo_extras(",".join(f"{prefix}={value}" for prefix, value in repos.items())).items():
        try:
            trees[prefix] = Tree(path, git(path, "rev-parse", f"{sha or 'HEAD'}^{{commit}}").strip(), prefix=prefix)
        except (subprocess.CalledProcessError, OSError):
            report.warn("task.json", f"соседний репозиторий {prefix}={path}{'@' + sha if sha else ''} недоступен, его ссылки не проверены")
    return trees


CAPABILITY_NAME = re.compile(r"^[\w.-]+$")


def check_capability(spec_dir, locate):
    """Действующий сценарий capability защищён тестом: у каждого есть тест, тест с `S-…` в имени найден адаптером
    в worktree. Тест без id сценария в имени (прежний `{repo, name}`) не ищется. У замещённого тестов быть не должно."""
    report, spec_dir = Report(), Path(spec_dir).resolve()
    capability = effective.read(spec_dir.parent).get(spec_dir.name)
    for scenario in (capability or {}).get("scenario", []):
        where, tests = f"scenarios.yaml:{scenario.get('id')}", scenario.get("tests") or []
        if scenario.get("superseded_by"):
            if tests:
                report.warn(where, f"замещён {scenario['superseded_by']}, а тесты остались ({len(tests)})")
            continue
        if not tests:
            report.error(where, "нет ни одного теста")
        for test in tests:
            name = test.get("name") if isinstance(test, dict) else test
            if not approvals.SCENARIO_ID.search(str(name)):
                continue
            if not isinstance(test, dict) or not test.get("suite"):
                report.error(where, f"тест без сьюта, адаптеру его не найти: {test}")
            elif locate(test) is None:
                report.error(where, f"тест {test.get('suite')} «{name}» не найден в worktree")
    if capability is None:
        report.error("scenarios.yaml", f"capability {spec_dir.name} нет ни в spec/{spec_dir.name}/, ни во влитых spec/changes")
    return report



RAISED = {"spec", "implementation", "rebase"}
DECISION_KINDS = {"fork", "rule"}
TITLE_WORDS = 8
UNOBSERVABLE = ("вызывается", "вызывает метод", "вызов")
VAGUE_WORDS = ("быстро", "корректно", "правильно", "как раньше", "как сейчас", "и т.д.", "и т.п.", "при необходимости",
               "соответствующ", "нормально", "вовремя")
VAGUE = re.compile(r"(?<!\w)(" + "|".join(re.escape(word) for word in VAGUE_WORDS) + r")\w*", re.IGNORECASE)
TASK_ID = re.compile(r"^[SDA]-(\d+)-")
MATRIX_FILE = "matrix-candidate.yaml"
NEGATION = re.compile(r"(?<!\w)(нет|не|отсутству\w*)(?!\w)")
PHRASE_BREAK = re.compile(r"[;,:]|[.!?]\s")
SIDE_EFFECT_OVERLAP = 25
MODES = {"full", "light"}
LIGHT_FACTS = ("forks", "irreversible", "footprint")
LIGHT_FOOTPRINT = 10


def norm(value):
    return approvals.flat(value).lower()


def draft_title(report, where, item, required=True):
    if required or item.get("title"):
        check_title(report, where, item)
    title = approvals.flat(item.get("title"))
    if len(title.split()) > TITLE_WORDS:
        report.warn(where, f"название длиннее {TITLE_WORDS} слов: «{title}»")
    if title.endswith("."):
        report.warn(where, f"название с точкой: «{title}»")


def check_enum(report, where, item, field, allowed, label):
    if item.get(field) not in (None, "") and item[field] not in allowed:
        report.error(where, f"{label} {item[field]!r}, допустимо: {', '.join(sorted(allowed))}")


def draft_ids(report, draft):
    ids = {}
    for kind, name in approvals.DRAFT_FILES.items():
        for item in draft[kind]:
            item_id = item.get("id")
            if not item_id:
                report.error(name, f"пункт без id: «{approvals.flat(item.get('title'))}»")
            elif item_id in ids:
                report.error(f"{name}:{item_id}", f"id {item_id} уже есть в {ids[item_id]}")
            else:
                ids[item_id] = name
    return ids


def draft_scenario(report, scenario, ids, decisions, foreign):
    where = f"scenarios.yaml:{scenario.get('id')}"
    require(report, where, scenario, ["given", "when", "then", "kind", "risk"])
    draft_title(report, where, scenario)
    check_enum(report, where, scenario, "kind", set(draft_pack.KIND_WORDS), "вид")
    check_enum(report, where, scenario, "risk", RISKS, "риск")
    check_enum(report, where, scenario, "source", set(draft_pack.SOURCE_WORDS), "источник")
    check_branch(report, where, scenario, ids, decisions, ("scenarios.yaml", "decisions.yaml"))
    check_variant_mentions(report, where, scenario, decisions, signed_known=False)
    for field in ("negative_of", "superseded_by"):
        if scenario.get(field) and ids.get(scenario[field]) != "scenarios.yaml" and not foreign(scenario[field]):
            report.error(where, f"{field}: сценария {scenario[field]} нет в scenarios.yaml")
    for linked in scenario.get("decisions") or []:
        if linked not in decisions:
            report.error(where, f"decisions: развилки {linked} нет в decisions.yaml")
    if norm(scenario.get("then")).startswith(UNOBSERVABLE):
        report.warn(where, "then начинается с вызова: это не исход, видимый снаружи (ответ, документ, внешний вызов, алерт)")
    for field in ("given", "when", "then"):
        for word in dict.fromkeys(match.group(0).lower() for match in VAGUE.finditer(approvals.flat(scenario.get(field)))):
            report.warn(where, f"{field}: расплывчатое «{word}» — два человека прочтут по-разному")


def moved_to_problem(retired):
    if isinstance(retired, dict) and "moved_to" in retired and not isinstance(retired["moved_to"], list):
        return f"retired.moved_to: {retired['moved_to']!r}, ожидается список сценариев"
    return None


def draft_retired(report, item, name, ids):
    if "retired" not in item:
        return
    where, retired = f"{name}:{item.get('id')}", item["retired"]
    if not isinstance(retired, dict) or not approvals.flat(retired.get("by")):
        report.error(where, "retired без by: чем снят — D-…, AM-… или причина словами")
        return
    if moved_to_problem(retired):
        report.error(where, moved_to_problem(retired))
    for target in listed(retired.get("moved_to")):
        if ids.get(target) != "scenarios.yaml":
            report.error(where, f"retired.moved_to: сценария {target} нет в scenarios.yaml")


def vanished(report, signed, ids):
    """Подписанный сценарий из файла не удаляют: снятие подписывает владелец, иначе подпись пропадает молча."""
    for entry in signed:
        item_id = str(entry.get("id") or "")
        if item_id.startswith("S-") and entry.get("verdict") == "approved" and item_id not in ids:
            report.error(f"scenarios.yaml:{item_id}", f"подписанный сценарий {item_id} исчез из спеки: пометь retired с причиной и moved_to или верни")


def overlaps(text, other):
    if len(other) < SIDE_EFFECT_OVERLAP:
        return False
    match = SequenceMatcher(a=text, b=other, autojunk=False).find_longest_match(0, len(text), 0, len(other))
    return match.size >= SIDE_EFFECT_OVERLAP


def side_effect_of(scenario, others):
    """Побочное следствие: `then` — одна фраза с отрицанием, а предусловие — чужое действие или исход: `given` повторяет
    чужие `when` или `then`, `when` — чужой `then`."""
    then = norm(scenario.get("then")).rstrip(".")
    if PHRASE_BREAK.search(then) or not NEGATION.search(then):
        return None
    given, when = norm(scenario.get("given")), norm(scenario.get("when"))
    return next((other.get("id") for other in others if other is not scenario and (
        overlaps(given, norm(other.get("when"))) or overlaps(given, norm(other.get("then"))) or overlaps(when, norm(other.get("then"))))), None)


def side_effects(report, scenarios):
    for scenario in scenarios:
        main = side_effect_of(scenario, scenarios)
        if main:
            report.warn(f"scenarios.yaml:{scenario.get('id')}", f"{scenario.get('id')} похоже на побочное следствие {main}: "
                                                               f"перенеси его Тогда в {main} или оставь с обоснованием")


def draft_replaces(report, scenario, capability):
    where, replaced = f"scenarios.yaml:{scenario.get('id')}", scenario.get("replaces")
    if not replaced:
        if scenario.get("kind") == "changed":
            report.warn(where, "changed без replaces: что он заменяет?")
    elif scenario.get("kind") != "changed":
        report.error(where, f"replaces у сценария kind: {scenario.get('kind')}; заменяет только changed")
    elif capability is None:
        report.warn(where, f"replaces: каталога spec/ над черновиком нет, {replaced} не проверить")
    elif replaced not in capability:
        report.error(where, f"replaces: сценария {replaced} нет в действующей спеке: ни в spec/<capability>/, ни во влитых spec/changes")
    else:
        superseded_before(report, where, scenario, replaced, capability)


def superseded_before(report, where, item, old_id, capability):
    by = ((capability or {}).get(old_id) or {}).get("superseded_by")
    if by and by != item.get("id"):
        report.warn(where, f"{old_id} уже замещён {by}: другая задача переписала его раньше, замещай {by} или открой развилку")


def draft_decision(report, decision, ids, foreign, dependents):
    where = f"decisions.yaml:{decision.get('id')}"
    require(report, where, decision, ["question"])
    draft_title(report, where, decision)
    check_enum(report, where, decision, "raised", RAISED, "raised")
    check_enum(report, where, decision, "kind", DECISION_KINDS, "вид")
    options = {option.get("id") for option in decision.get("options") or []}
    if len(options) < 2:
        report.error(where, f"вариантов {len(options)}, у развилки их не меньше двух")
    for field in ("recommendation", "implemented"):
        if decision.get(field) not in (None, "") and decision[field] not in options:
            report.error(where, f"{field}: варианта {decision[field]!r} среди вариантов нет")
    for field, target in (("scenarios", "scenarios.yaml"), ("assumptions", "assumptions.yaml")):
        for linked in decision.get(field) or []:
            if ids.get(linked) != target:
                report.error(where, f"{field}: пункта {linked} нет в {target}")
    for option in decision.get("options") or []:
        for linked in option.get("rewrites") or []:
            if ids.get(linked) != "scenarios.yaml":
                report.error(where, f"rewrites варианта {option.get('id')}: сценария {linked} нет в scenarios.yaml")
        if COST_ONLY.match((option.get("consequence") or "").strip()):
            report.warn(where, f"consequence варианта {option.get('id')} говорит только о цене правки — опиши поведение системы при этом варианте")
    if decision.get("supersedes") and ids.get(decision["supersedes"]) != "decisions.yaml" and not foreign(decision["supersedes"]):
        report.error(where, f"supersedes: развилки {decision['supersedes']} нет в decisions.yaml")
    if dependents and not decision.get("blocking"):
        report.warn(where, f"от неё через requires зависят {', '.join(dependents)}, а blocking не true")
    if (decision.get("raised") or "spec") == "spec" and decision.get("recommendation") in (None, ""):
        report.warn(where, "нет recommendation у развилки raised: spec")


def check_verification_plan(report, where, assumption):
    if "verification_plan" not in assumption:
        return
    plan = assumption["verification_plan"]
    if not isinstance(plan, dict):
        report.error(where, "verification_plan должен быть объектом")
        return
    if plan.get("kind", "observation") not in ("contract", "observation"):
        report.error(where, "verification_plan.kind должен быть contract или observation")
    for key in ("environment", "expected", "owner", "blocked_by"):
        if key == "blocked_by" and key not in plan:
            continue
        if not isinstance(plan.get(key), str) or not plan[key].strip():
            report.error(where, f"verification_plan.{key} должен быть непустой строкой")


def draft_assumption(report, assumption):
    where = f"assumptions.yaml:{assumption.get('id')}"
    require(report, where, assumption, ["assumption", "system", "status", "severity"])
    draft_title(report, where, assumption, required=False)
    check_verification_plan(report, where, assumption)
    check_enum(report, where, assumption, "status", ASSUMPTION_STATUSES, "статус")
    check_enum(report, where, assumption, "severity", RISKS, "важность")


def exclusive(first, second):
    """Сценарии разных ветвей одной развилки или связанные `exclusive_with` не бывают верны вместе."""
    one, other = first.get("requires") or {}, second.get("requires") or {}
    return (second.get("id") in (first.get("exclusive_with") or []) or first.get("id") in (second.get("exclusive_with") or [])
            or (one.get("decision") and one.get("decision") == other.get("decision") and one.get("option") != other.get("option")))


def draft_scenario_set(report, scenarios, change):
    """Снятые сценарии остаются братьями своих позитивных, но сами не проверяются."""
    negated = {scenario["negative_of"] for scenario in scenarios if scenario.get("negative_of")}
    scenarios = [scenario for scenario in scenarios if not scenario.get("retired")]
    by_id = {scenario.get("id"): scenario for scenario in scenarios}
    for scenario in scenarios:
        for other in scenario.get("exclusive_with") or []:
            if other in by_id and scenario.get("id") not in (by_id[other].get("exclusive_with") or []):
                report.warn(f"scenarios.yaml:{scenario.get('id')}", f"exclusive_with не взаимен: {other} не исключает {scenario.get('id')}; в очереди пара и так взаимна")
    covered_rules = {by_id[item_id].get("rule") for item_id in negated if item_id in by_id and by_id[item_id].get("rule")}
    for scenario in scenarios:
        if (scenario.get("kind") == "new" and not scenario.get("negative_of") and scenario.get("id") not in negated
                and not (scenario.get("rule") and scenario["rule"] in covered_rules)):
            report.error(f"scenarios.yaml:{scenario.get('id')}", "new без негативного брата: ни один сценарий не ссылается на него через negative_of")
    guards, touches = sum(scenario.get("kind") == "guard" for scenario in scenarios), change.get("touches") or []
    if touches and not guards:
        report.error("change.yaml", f"touches: пунктов {len(touches)}, а guard-сценариев нет")
    elif guards < len(touches):
        report.warn("change.yaml", f"touches: пунктов {len(touches)}, а guard-сценариев {guards}")
    for number, first in enumerate(scenarios):
        for second in scenarios[number + 1:]:
            same = (norm(first.get("given")), norm(first.get("when"))) == (norm(second.get("given")), norm(second.get("when")))
            if same and norm(first.get("then")) != norm(second.get("then")) and not exclusive(first, second):
                report.error(f"scenarios.yaml:{first.get('id')}", f"противоречие или недостающая ветвь: у {second.get('id')} те же given и when, "
                                                                   "а then другой; разведи их exclusive_with или requires")
    side_effects(report, scenarios)


def draft_mode(report, draft):
    change = draft["change"]
    check_enum(report, "change.yaml", change, "mode", MODES, "режим")
    if change.get("mode") != "light":
        return
    forks = [decision.get("id") for decision in draft["decision"] if decision.get("kind") != "rule"]
    high = [scenario.get("id") for scenario in draft["scenario"] if scenario.get("risk") == "high"]
    if forks:
        report.error("change.yaml", f"mode: light, а в decisions.yaml развилки: {', '.join(forks)}")
    if high:
        report.error("change.yaml", f"mode: light, а сценарии risk: high: {', '.join(high)}")
    facts = change.get("facts")
    missing = [key for key in LIGHT_FACTS if key not in facts] if isinstance(facts, dict) else LIGHT_FACTS
    if missing:
        report.error("change.yaml", f"mode: light без facts: {', '.join(missing)}")
        return
    if facts["irreversible"] not in (False, "no"):
        report.error("change.yaml", f"facts.irreversible: {facts['irreversible']!r}; light — только без необратимых шагов, no")
    if facts["forks"] != len(forks):
        report.error("change.yaml", f"facts.forks: {facts['forks']}, а развилок в decisions.yaml {len(forks)}")
    if not isinstance(facts["footprint"], int) or isinstance(facts["footprint"], bool):
        report.warn("change.yaml", f"facts.footprint: {facts['footprint']!r}, ожидается число файлов")
    elif facts["footprint"] > LIGHT_FOOTPRINT:
        report.warn("change.yaml", f"facts.footprint: {facts['footprint']} файлов, для light больше {LIGHT_FOOTPRINT}: точно не full?")


def draft_abandoned(report, change):
    mark = change.get("abandoned")
    if "abandoned" in change and not (isinstance(mark, dict) and approvals.flat(mark.get("reason"))):
        report.error("change.yaml", "abandoned без reason: почему брошено?")


def draft_capability(report, change):
    """Без capability черновик пока только предупреждается: живые задачи начаты до поля, ошибка держала бы их Stop-хук."""
    names = [("change.yaml", change.get("capability"))]
    names += [(f"change.yaml:{item.get('id')}", item["capability"]) for item in change.get("amendments") or []
              if isinstance(item, dict) and "capability" in item]
    if not change.get("capability") and not approvals.abandoned(change):
        report.warn("change.yaml", "нет capability: после мержа задача будет действовать под именем задачи строчными")
    for where, name in names:
        if name is not None and not CAPABILITY_NAME.match(str(name)):
            report.error(where, f"capability: {name!r} — ожидается одно слово (буквы, цифры, «-», «_», «.»)")


def listed(value):
    return value if isinstance(value, list) else []


def check_amendments(report, non_goals, amendments, pack=None):
    """Поправки рамок: поля, индексы non_goals, уникальные id. Поправка с `round` — только по решению владельца в раунде
    `amendment` пакета; без каталога пакета раунды не проверяются. Поправка без `round` — ручная, только предупреждение."""
    if not isinstance(amendments, list):
        report.error("change.yaml", "amendments: ожидается список поправок")
        return
    seen = set()
    for amendment in amendments:
        if not isinstance(amendment, dict):
            report.error("change.yaml", f"amendments: поправка {amendment!r} не словарь")
            continue
        where = f"change.yaml:{amendment.get('id') or 'amendments'}"
        require(report, where, amendment, ("id", "at", "what", "removes_non_goals"))
        if amendment.get("id") in seen:
            report.error(where, f"id {amendment['id']} уже есть в amendments")
        seen.add(amendment.get("id"))
        indexes = listed(amendment.get("removes_non_goals"))
        unknown = [index for index in indexes if type(index) is not int or not 0 <= index < len(non_goals)]
        if unknown or "removes_non_goals" in amendment and not isinstance(amendment["removes_non_goals"], list):
            report.error(where, f"removes_non_goals: {amendment['removes_non_goals']!r}, ожидаются индексы non_goals от 0 до {len(non_goals) - 1}")
        if "round" not in amendment:
            report.warn(where, "поправка без раунда: проверь, что её вписал владелец")
        elif pack is not None:
            amendment_round(report, where, amendment, indexes, pack)


def amendment_round(report, where, amendment, indexes, pack):
    """Раунд `amendment` с пунктом, чей `what` совпадает с поправкой; снимать можно только пункты, снятые владельцем в нём."""
    number = amendment["round"]
    request = (rounds.read_complete_json(rounds.rounds_dir(pack) / f"{number}-request.json") if type(number) is int else None) or {}
    what = approvals.flat(amendment.get("what"))
    decided = [item for item in request.get("items") or [] if request.get("kind") == "amendment" and approvals.flat(item.get("what")) == what]
    if not decided:
        report.error(where, f"поправка {amendment.get('id')} без решения владельца в раунде {number}")
        return
    owner = {item.get("index") for item in decided}
    extra = [index for index in indexes if index not in owner]
    if extra:
        report.error(where, f"снимает пункты {extra}, а владелец в раунде {number} снял {sorted(owner)}")


def draft_matrix(report, data, ids):
    if not isinstance(data, dict):
        report.error(MATRIX_FILE, "ожидается словарь с dimensions и cells")
        return
    for cell in archive.normalize_matrix(data)["cells"]:
        where = f"{MATRIX_FILE}:{cell['cell']}"
        if "na" in cell:
            if cell["na"] in ("n/a", True) and not cell.get("note"):
                report.error(where, "n/a без причины")
            continue
        scenarios = [item for item in cell["scenarios"] if item]
        if not scenarios:
            report.error(where, "ни сценария, ни n/a с причиной")
        for item in scenarios:
            if ids.get(item) != "scenarios.yaml":
                report.error(where, f"сценария {item} нет в scenarios.yaml")


def check_draft(spec_dir, pack=None):
    """Черновик до подписи, только по YAML: без git. Ссылки на пункты чужих задач (другой номер в id) —
    на capability, их здесь не проверить. `pack` — каталог пакета с раундами: по нему сверяются поправки рамок."""
    report, spec_dir = Report(), Path(spec_dir)
    try:
        draft = gate.load_spec(spec_dir)
        matrix = (yaml.safe_load((spec_dir / MATRIX_FILE).read_text()) or {}) if (spec_dir / MATRIX_FILE).exists() else None
        living = effective.items_by_id(spec_dir)
        capability, capability_decisions = (living["scenario"], living["decision"]) if living else (None, None)
        signed = gate.read_list(spec_dir / "approvals.yaml")
    except (OSError, ValueError, yaml.YAMLError) as error:
        report.error(str(spec_dir), str(error))
        return report
    task = re.sub(r"\D", "", str(draft["change"].get("task") or ""))

    def foreign(item_id):
        match = TASK_ID.match(str(item_id))
        return bool(task and match and match.group(1) != task)

    ids = draft_ids(report, draft)
    decisions = {decision.get("id"): decision for decision in draft["decision"]}
    dependents = {}
    for scenario in draft["scenario"]:
        dependents.setdefault((scenario.get("requires") or {}).get("decision"), []).append(scenario.get("id"))
        draft_scenario(report, scenario, ids, decisions, foreign)
        draft_replaces(report, scenario, capability)
        draft_retired(report, scenario, "scenarios.yaml", ids)
    for decision in draft["decision"]:
        draft_decision(report, decision, ids, foreign, dependents.get(decision.get("id"), []))
        if decision.get("supersedes"):
            superseded_before(report, f"decisions.yaml:{decision.get('id')}", decision, decision["supersedes"], capability_decisions)
    for assumption in draft["assumption"]:
        draft_assumption(report, assumption)
        draft_retired(report, assumption, "assumptions.yaml", ids)
    vanished(report, signed, ids)
    draft_scenario_set(report, draft["scenario"], draft["change"])
    draft_mode(report, draft)
    draft_abandoned(report, draft["change"])
    draft_capability(report, draft["change"])
    if "amendments" in draft["change"]:
        check_amendments(report, listed(draft["change"].get("non_goals")), draft["change"]["amendments"], pack)
    if matrix is not None:
        draft_matrix(report, matrix, ids)
    return report


def stale_items(root, inputs, since, to="HEAD"):
    changed = set(git(root, "diff", "--name-only", since, to).split())
    stale = []
    for name in ("claims.json", "assumptions.json", "decisions.json"):
        _, items = read_items(Path(inputs) / name)
        for item in items or []:
            touched = sorted({CODE_REF.match(str(ref)).group(1) for ref in item.get("code", [])} & changed)
            if touched:
                stale.append({"id": item.get("id"), "title": item.get("title") or "", "files": touched})
    return stale


def test_path(settings):
    return adapters.load(settings["test_index"]).TEST_PATH if settings["test_index"] else DEFAULT_TEST_PATH


def test_locator(repo, repo_extra="", config_path=None):
    """Тело теста по адаптеру проекта: в основном worktree или в соседнем — по префиксу модуля либо по `repo` теста."""
    root = config.repo_root(repo)
    adapter = adapters.load(config.load(config_path, root)["test_index"])
    extras = {prefix: config.repo_root(path) for prefix, (path, _) in task_pack.repo_extras(repo_extra).items()}

    return lambda test: task_pack.locate_test(adapter, root, extras, test)


def check_journal(spec_dir, journal_path, locate):
    """Журнал исполнителя против спеки: из него строятся карточки «тест про это». Тест, которого нет в worktree,
    не подписать; сценарий с тестами без записи — без карточки. Подписанный сценарий без тестов — долг реализации, его считает gate."""
    spec_dir, journal_path = Path(spec_dir), Path(journal_path)
    if not journal_path.exists():
        return [{"where": journal_path.name, "message": "файла нет"}]
    scenarios = {scenario.get("id"): scenario for scenario in gate.load_spec(spec_dir)["scenario"] if not approvals.retired_of(scenario)}
    records = {record["scenario"]: record for record in pin_pack.merge_journal(pin_pack.load_journal(journal_path))}
    errors = [{"where": f"{journal_path.name}:{record['scenario']}", "message": f"тест «{test.get('suite')} {test.get('name')}» не найден в worktree"}
              for record in records.values() if record["scenario"] in scenarios for test in record["tests"] if locate(test) is None]
    return errors + [{"where": f"{journal_path.name}:{scenario_id}", "message": "нет записи в журнале, карточку теста не собрать"}
                     for scenario_id, scenario in scenarios.items() if scenario_id not in records and scenario.get("tests")]


def pack_journal_errors(saved):
    """Ошибки журнала пакета по аргументам pack.yaml; сбой адаптера — одна ошибка, а не падение пересборки или проверки."""
    if not saved.get("spec") or not saved.get("journal"):
        return []
    try:
        locate = test_locator(saved["repo"], saved.get("repo_extra") or "", saved.get("config") or None)
        return check_journal(saved["spec"], saved["journal"], locate)
    except Exception as error:
        return [{"where": Path(saved["journal"]).name, "message": f"проверка журнала упала: {error}"}]


def capability_main(args):
    try:
        locate = test_locator(args.repo, args.repo_extra, args.config)
    except (ValueError, FileNotFoundError) as error:
        print(error, file=sys.stderr)
        return 1
    report = check_capability(args.spec, locate)
    print(report.json() if args.json else report.text())
    return 1 if report.errors else 0


def main(argv=None, prog=None):
    parser = argparse.ArgumentParser(prog=prog, description="Проверка пакета review-pack перед сборкой страницы и черновика спеки до подписи")
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check", help="проверить файлы пакета против проверяемого коммита")
    check.add_argument("--inputs", required=True)
    check.add_argument("--base", default="origin/master")
    check.add_argument("--head", default="HEAD")
    check.add_argument("--draft", action="store_true", help="пакет из черновика спеки: без diff, покрытия файлов и индекса тестов")
    config.add_argument(check)
    stale = commands.add_parser("stale", help="пункты, чей код изменился после разбора")
    stale.add_argument("--inputs", required=True)
    stale.add_argument("--since", help="коммит, по которому собран пакет; по умолчанию head из pack.json")
    stale.add_argument("--to", default="HEAD")
    draft = commands.add_parser("draft", help="черновик спеки до подписи: ссылки, ветви, негативные братья, guard, противоречия, матрица")
    draft.add_argument("--spec", required=True, help="каталог черновика spec/changes/KO-<n>")
    capability = commands.add_parser("capability", help="сценарии capability действующей спеки (spec/<capability>/ и влитые spec/changes): у каждого есть тест, и он найден в worktree")
    capability.add_argument("--spec", required=True, help="spec/<capability>: каталога может не быть, если capability есть только во влитых задачах")
    capability.add_argument("--repo", default=".", help="worktree с тестами")
    capability.add_argument("--repo-extra", default="", help="соседние worktree для тестов: префикс=путь через запятую, как у task-pack")
    config.add_argument(capability)
    for command in (check, stale, draft, capability):
        command.add_argument("--json", action="store_true", help="результат JSON в stdout вместо текста")
    args = parser.parse_args(argv)
    if args.command == "capability":
        return capability_main(args)
    if args.command == "draft":
        report = check_draft(args.spec)
        print(report.json() if args.json else report.text("Черновик в порядке"))
        return 1 if report.errors else 0
    root = config.repo_root()

    if args.command == "check":
        report = validate(root, args.inputs, args.base, args.head, test_path(config.load(args.config, root)), args.draft)
        print(report.json() if args.json else report.text())
        return 1 if report.errors else 0

    since = args.since or (json.loads((Path(args.inputs) / "pack.json").read_text()) if (Path(args.inputs) / "pack.json").exists() else {}).get("head")
    if not since:
        print("Не знаю, по какому коммиту собран пакет: укажи --since")
        return 1
    items = stale_items(root, args.inputs, since, args.to)
    if args.json:
        print(json.dumps({"items": items}, ensure_ascii=False, indent=1))
        return 0
    for item in items:
        print(f"{item['id']}: {item['title']} — {', '.join(item['files'])}")
    print(f"Устарело пунктов: {len(items)}" if items else "Код пунктов после разбора не менялся")
    return 0


if __name__ == "__main__":
    sys.exit(main())
