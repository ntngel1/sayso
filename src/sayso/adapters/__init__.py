"""Адаптер тестового фреймворка — модуль с именами:

- `TEST_PATH` — регулярное выражение путей тестовых файлов;
- `index(root, base, head=None)` — `{"head", "base", "dirty", "items": [{"file", "spec", "tests": [{"group", "name", "line", "new"}]}]}`;
- `verdict(log_text, exit_code=0, module=None)` — `{"status", "failed", "passed"}` по логу прогона и коду завершения,
  status из killed|survived|broken|no-tests; `incomplete: true` — тесты упали, но прогон оборван до итога;
  `reason` у broken — почему прогон не дал результата; `killers(log_text)` — имена упавших тестов;
- `test_source(root, module, suite, name, revision=None)` — `{"file", "line", "lines", "truncated"}`: файл и тело теста
  в заданной git-ревизии либо в рабочем дереве или None. `truncated: true` означает, что адаптер не смог выделить полное тело;
- `test_names(text)` — имена тестов в тексте тестового файла, включая выключенные;
- `test_bodies(text)` — `{имя: {"line", "lines"}}`: полные тела тестов в тексте файла, включая выключенные,
  без имени в строке объявления — по ним `sayso weakening` узнаёт переименованный и перенесённый тест.
  `truncated: true` — адаптер смог выделить только часть тела;
- `disabled_tests(text)` — `[{"name", "line"}]`: тесты, выключенные или пропускаемые по замыслу (у scalatest —
  `ignore`, `pending`, `cancel(`, `assume(`);
- `ASSERT_LINE` — регулярное выражение строки с ассертом; объявление теста под него не подходит.
"""
import importlib


def load(name):
    if not name:
        raise ValueError("в конфиге проекта не задан test_index (например, test_index: scalatest)")
    try:
        return importlib.import_module(f"sayso.adapters.{name}")
    except ModuleNotFoundError as error:
        raise ValueError(f"нет адаптера тестов {name}") from error
