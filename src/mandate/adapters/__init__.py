"""Адаптер тестового фреймворка — модуль с тремя именами:

- `TEST_PATH` — регулярное выражение путей тестовых файлов;
- `index(root, base, head=None)` — `{"head", "base", "dirty", "items": [{"file", "spec", "tests": [{"group", "name", "line", "new"}]}]}`;
- `verdict(log_text)` — `(status, failed, passed)` по логу прогона, status из killed|survived|broken|no-tests;
  `killers(log_text)` — имена упавших тестов.
"""
import importlib


def load(name):
    if not name:
        raise ValueError("в конфиге проекта не задан test_index (например, test_index: scalatest)")
    try:
        return importlib.import_module(f"mandate.adapters.{name}")
    except ModuleNotFoundError as error:
        raise ValueError(f"нет адаптера тестов {name}") from error
