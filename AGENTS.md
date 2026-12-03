# Additional Conventions Beyond the Built-in Functions

As this project's AI coding tool, you must follow the additional conventions below, in addition to the built-in functions.

# sayso

CLI `sayso` (Python-пакет `src/sayso`) и плагин Claude Code (`plugin/`) для пакета проверки
большого изменения. Описание и подключение — `README.md`, формат спецификаций — `docs/spec-format.md`.

## Стек и команды

- Python 3.12+, зависимости и запуск — через uv; новые зависимости — только при явной нужде, сейчас одна (`pyyaml`).
- Тесты — `unittest`: `uv run python -m unittest discover tests`. Перед коммитом все тесты зелёные.
- Правила, скиллы и агенты правятся в `.rulesync/`, хуки настраиваются в `.rulesync/hooks.jsonc`.
  `AGENTS.md`, `plugin/skills/`, `plugin/agents/` и `plugin/hooks/hooks.json` генерируются: `npm ci`,
  затем `npm run rulesync:generate`; проверка актуальности — `npm run rulesync:check`.
  Общая логика хуков — `src/sayso/hooks/`, в `plugin/hooks/` — обёртки CLI.
  Конфигурация Codex генерируется в `src/sayso/codex_assets/` и устанавливается `sayso setup-codex --repo <проект>`.
  Бандл DeepSeek Harness собирается `sayso setup-dsh --repo <проект>` в `.dsh/bundles/sayso-hooks` поверх моста Claude Code hooks.
  Плагин OpenCode V2 — `src/sayso/opencode_assets/`, установка скилла и плагина — `sayso setup-opencode --repo <проект>`.
  Манифесты и eval-кейсы остаются в `plugin/`.
- Плагин после правок: `claude plugin validate plugin` и `claude plugin validate .`.
- CLI из репозитория: `uv run sayso <команда> …`.

## Устройство

- `cli.py` только раздаёт подкоманды, у каждого модуля своя `main(argv, prog)`.
- Всё проектное — в `spec/config.yaml` проверяемого репозитория (`config.py`, таблица ключей — в `README.md`).
  В ядре и в плагине нет имён конкретных проектов, языков и систем сборки.
- Особенности тестового фреймворка — в адаптере `src/sayso/adapters/<имя>.py`: `TEST_PATH`, `index`,
  `verdict`, `killers` (контракт — в `adapters/__init__.py`).
- Новый ключ конфига — в `DEFAULTS` в `config.py`, в таблицу `README.md` и, если нужно, в пример
  `docs/example-config.online.yaml`. Неизвестные ключи конфиг отвергает.
- Шаблоны страниц — `src/sayso/templates/`. Исходники скилла и контрактов помощников — `.rulesync/skills/review-pack/`,
  агентов — `.rulesync/subagents/`. Команды в них пишутся как `sayso <команда>`.

## Стиль

- Повторяй стиль соседних файлов: короткие функции, стандартная библиотека, `argparse`, `pathlib`, `subprocess`.
- Комментариев по умолчанию нет. Исключение — «почему» про неочевидное ограничение, по-русски.
- Сообщения CLI, документы, скилл и контракты — на русском.
- Тест — один сценарий поведения, имя `test_<что_происходит>`, фикстуры во временных каталогах.
- DRY, KISS, YAGNI: не добавлять абстракций и ключей конфига «на будущее».

## Коммиты

Subject по-английски в повелительном наклонении, без тела.
