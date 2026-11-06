# mandate

Пакет проверки большого изменения для человека вместо плоского diff. Агент раскладывает изменение на
потоки, составляет реестр утверждений с уровнем доказательства, выписывает решения, принятые без
владельца, и допущения о внешних системах, а затем ломает ключевые правила мутациями и проверяет, что
тесты это замечают. Всё собирается в одну HTML-страницу. Владелец разбирает очередь и отправляет
замечания агенту пачками через локальный сервер.

Репозиторий состоит из двух частей:

- **CLI `mandate`** (Python-пакет в `src/mandate`) — индекс тестов, проверка пакета, сборка страницы,
  сервер проверок, пачки замечаний и мутации;
- **плагин Claude Code** (`plugin/`) — скилл `review-pack` и агенты `cartographer`, `assumption-auditor`, `analyst` и `judge`.

Инструменты выделены из ветки `no-jira/review-pack` репозитория online, коммит `9f8137298`.
Формат файлов спецификаций описан в [docs/spec-format.md](docs/spec-format.md).

## Установка CLI

Нужны Python 3.12+ и [uv](https://docs.astral.sh/uv/).

```bash
uv tool install --editable /path/to/mandate
mandate --help
```

Команды запускаются из корня проверяемого репозитория. Корень определяется через `git rev-parse --show-toplevel`.

| Команда | Что делает |
| :- | :- |
| `mandate tests-index --base <база> --out tests.json [--head <sha>]` | индекс тестов изменённых спеков |
| `mandate validate check --inputs <пакет> --base <база> --head <sha> [--json]` | проверка пакета против коммита; `--json` — `{errors, warnings}` из `{where, message}`, код как без него |
| `mandate validate draft --spec <черновик> [--json]` | черновик спеки до подписи, только по YAML, без пакета и git: id и обязательные поля, ссылки и ветви, взаимность `exclusive_with`, негативные братья у `new`, guard при `touches`, одинаковые given/when с разным then, `n/a` без причины в `matrix-candidate.yaml`, `mode: light` с развилкой, `high` или без `facts`, `abandoned` без `reason`; предупреждения — развилка без `blocking`, нет `recommendation`, `then` про вызов, расплывчатые слова, длинный `title`; код 1 при ошибках |
| `mandate validate stale --inputs <пакет> [--json]` | пункты, чей код изменился после разбора; `--json` — `{items: [{id, title, files}]}` |
| `mandate page --inputs <пакет> --title … --out page.html [--weakening weakening.json]` | сборка страницы; `--weakening` — группа «Что ослабло» после мутаций, пункт `w<n>` на файл |
| `mandate serve --inputs <пакет>` | общий сервер проверок на `127.0.0.1:8765` |
| `mandate rounds pending\|release\|check …` | пачки замечаний |
| `mandate mutations --mutations plan.json [--head <sha>]` | мутационная проверка: `killed` с `incomplete: true` — тесты упали, но прогон оборван до итога; `broken` с `reason` — прогон не дал результата (ошибка компиляции, `sbt server disconnected`, код завершения); `no-tests` — сьют не найден в модуле плана или в итоге 0 тестов |
| `mandate mutations-plan --journal <журнал> --out plan.json [--commits sha,sha] [--repo <worktree>]` | план мутаций из `mutation` журнала исполнителя: фильтр по коммитам (префикс sha), слияние одинаковых правок с общими `claims` и сьютами, `if (true\|false) {` → `if (!(<условие>)) {`; `from` (`then` или `code`) переносится в план, а `mutations` — в результат; с `--repo` правка, чей `old` встречается в файле не ровно один раз, в план не попадает и печатается списком |
| `mandate triage --results <mutations.json> <id> <класс> [--why "…"]` | класс выжившей мутации в результатах на месте: `equivalent` — поведение не меняется, `diagnostic` — исход не наблюдаем тестами по замыслу, `runner` — сбой прогона, `real` — тест не защищает; `--why` обязателен для `equivalent` и `diagnostic`; `--list` — выжившие с классом и `why`; долгом `gate` остаются выжившие без класса и с `real` |
| `mandate weakening --base <база> [--head <sha>] [--out weakening.json] [--json]` | ослабленные тесты по diff `merge-base..head` тестовых файлов (`TEST_PATH` адаптера): файл удалён, тест исчез, тест выключен (`ignore`, `pending`, `cancel`, `assume` у scalatest), удалены строки с ассертами — до 5 на файл, остальное счётчиком `more`; `{head, base, items: [{file, findings}]}`, код 0 при любых находках |
| `mandate draft-pack --draft <черновик> --out <пакет> --head <sha> [--unsigned] [--force]` | черновик спеки в пакет консоли для подписи; `--unsigned` — только пункты без действующей подписи; сначала `validate draft`: при ошибках пакет не собирается без `--force` |
| `mandate approve --pack <пакет> --draft <черновик> --by <имя> [--replace]` | подписи по оценкам консоли в `approvals.yaml` черновика: сливает с прежними, `--replace` — перезапись |
| `mandate pin-pack --spec <спека> --journal <журнал> --repo <worktree> --out <пакет> --head <sha> --title …` | журнал исполнителя в пакет консоли: сценарий, тело теста, красный прогон, мутация |
| `mandate pin-approve --pack <пакет> --spec <спека> --journal <журнал> --by <имя>` | подписи «тест про это» в `pins.yaml` спеки изменения |
| `mandate task-pack --spec <спека> --journal <журнал> --repo <worktree> --out <пакет> --head <sha> --title … [--mutations …] [--weakening weakening.json] [--judge judge.yaml]` | один пакет на задачу: развилки, `high`-тесты, изменившиеся после подписи тесты и переподписи в одной очереди, подписанное — только для чтения; `approve` пишет из него и `approvals.yaml`, и `pins.yaml`; `--weakening` — группа «Что ослабло» во вкладке «Тесты», пункт `verify:w<n>` на файл, оценка уходит к остатку сверки; `--judge` — вердикты судьи: у `high`-теста без мутации в журнале `protects` по текущему телу засчитывается вместо пойманной мутации, в `pins.yaml` — `judge: true` |
| `mandate questions --draft <черновик> [--out <файл>]` | вопросы продукту по предварительным подписям `approvals.yaml` — markdown пачкой |
| `mandate rebase-check --draft <черновик> --old-base <sha> --new-base <ref> [--branch <ref>] [--out <файл>]` | файлы `touches`, `files.yaml` capability из `touches` и ветки, которые менялись в master после базы, с коммитами — вход помощника rebase |
| `mandate archive --spec <черновик> --capability <имя> [--amendment-capability AM-…=<имя>] [--matrix-candidate <файл>] [--repo <worktree>] [--base <sha>] [--dry-run] [--keep]` | подписанное — в `spec/<capability>/`, файлы задачи и тестов подписанных сценариев — в `files.yaml` capability; брошенное не архивируется; без `base` в `change.yaml` и `--base` `files.yaml` не пишется |
| `mandate files touched --spec <черновик> [--repo <worktree>] [--base <sha>] [--head <ref>] [--json]` | diff `base...head` ∩ `files.yaml` всех capability; capability не из `touches` помечена «вне touches»; `--json` — `{capabilities: [{name, files, in_touches}]}`, код 0 всегда |
| `mandate files rules [--repo <worktree>] <путь>… [--json]` | правила `kind: rule`, затем подписанные решения capability, чей `files.yaml` содержит путь, с выбранным вариантом; `--json` — `{capabilities: [{name, rules, decisions}]}` из `{id, title, chosen, text, note?}` |
| `mandate status --spec <спека> [--pack <пакет>] [--json]` | состояние задачи только чтением: счётчики спеки, открытые развилки и переделки, `provisional`, подписи тестов `high`, пакет (отстал ли от `HEAD`, устаревшие пункты, пачки без ответа, `weakening` — число файлов с ослабленными тестами из `--weakening` в `pack.yaml`), `outside_touches` — задетые capability вне `touches` (с `--pack` и `base` в `change.yaml`; сбой подсчёта — `outside_touches_error` вместо него, код прежний), долг `gate`, `mode`, `pins.judged` — подписи `high`-тестов по судье, фаза `abandoned` / `intake` / `approve` / `implement` / `pin` / `verify` / `ready` и одна строка «что дальше»; без `--spec` спека берётся из `pack.yaml`, код 2 — ошибка чтения |
| `mandate gate --spec <спека> [--compare compare.yaml] [--mutations <файлы>] [--verify] [--out gate.json] [--json] [--fail-on fail\|concerns]` | долг решений изменения: развилки и сценарии без действующей подписи, `provisional`, скрытое поведение, выжившие мутации без класса или с `real` (разобранные — в `triaged`, не долг), непроверенные допущения `high`, `high`-сценарии без подписи теста; `--verify` — выполнить `verify.command` допущений из корня репозитория (60 с на команду), результат в `verified: [{id, ok, took, tail}]`, проваленная проверка `high` — долг даже при `confirmed` и подписанном риске; вердикт `pass` / `concerns` (весь долг под waiver из `waivers.yaml`) / `fail`, код 1 при `fail` (с `--fail-on concerns` — и при `concerns`), 2 — ошибка чтения; брошенное (`abandoned` в `change.yaml`) — `pass` с `abandoned: true` |
| `mandate rebase-merge --draft <черновик> --rebase rebase.yaml` | новые сценарии и развилки помощника в черновик, пометка `rebase` у задетых сценариев; повторный запуск ничего не меняет |

Черновик спеки подписывается в той же консоли: `draft-pack` превращает сценарии в утверждения, развилки — в
решения, допущения переносит как есть; id пунктов сохраняются. Затем `validate check --draft` и `page --draft`
проверяют и собирают пакет без diff и индекса тестов, но со ссылками на код по `--head`. Оценки владельца
`approve` переводит в подписи с хэшем текста пункта: «верно» — `approved`, «ошибка» — `rejected`,
«оставить» — рекомендация, альтернатива или своё — выбор владельца, вопросы подписью не считаются.
Пункт, чей текст в черновике изменился после сборки пакета, не подписывается.
Существующий `approvals.yaml` `approve` сливает: подписи пунктов вне пакета остаются как были, пункты пакета
берутся из новых оценок, пункт пакета без оценки теряет прежнюю подпись; `--replace` перезаписывает файл целиком.
Развилки исполнителя после подписанной спеки — `draft-pack --unsigned`: в пакет идут пункты без записи в
`approvals.yaml` черновика и пункты, подписанные по прежнему тексту, — у них на карточке прежняя подпись.

Фаза Pin идёт в той же консоли: `pin-pack` делает пункт из каждой записи журнала исполнителя, `high` — первыми.
На карточке Дано/Когда/Тогда, тесты из журнала с телом из worktree (адаптер тестов, не больше 60 строк),
красный прогон, коммиты и мутация. Пакет узнаётся по `pin.json`, поэтому `validate check` и `page` собирают
его без флагов и без diff. `pin-approve` переводит «тест про это» в `approved`, «не про это» с обязательным
комментарием — в `rejected`, с хэшем тела теста, которое видел владелец. Сценарий или тесты журнала,
изменившиеся после сборки пакета, не подписываются. Когда `pins.yaml` есть, `validate check` предупреждает
о `high`-сценарии без подписи и о подписи к старому телу теста.

Вместо отдельных `draft-pack --unsigned` и `pin-pack` на каждую часть — один пакет задачи `task-pack`
(узнаётся по `task.json`): вкладки фаз и общая очередь подписи, подробности — в `docs/spec-format.md`.

У команд, которым нужен конфиг проекта, есть флаг `--config`. По умолчанию это `spec/config.yaml` в корне репозитория.

## Конфиг проекта

Всё, что зависит от проекта, лежит в `spec/config.yaml` проверяемого репозитория. Пример для
монорепозитория online — [docs/example-config.online.yaml](docs/example-config.online.yaml).

| Ключ | Кто читает | Смысл |
| :- | :- | :- |
| `test_index` | `tests-index`, `validate`, `page`, `mutations` | адаптер тестов из `mandate.adapters`, сейчас есть `scalatest` |
| `test_command` | `mutations` | шаблон прогона набора спек, подстановки `{module}` и `{tests}` |
| `compile_command` | `mutations` | необязательно: один раз перед мутациями, при ошибке прогон останавливается |
| `cleanup_command` | `mutations` | необязательно: после прогона, например остановить сервер сборки |
| `lock_file` | `mutations` | файл блокировки, `{uid}` заменяется на uid; общий файл исключает одновременные прогоны с другими скриптами проекта |
| `runs_dir` | `mutations` | каталог логов прогона относительно корня репозитория |
| `browse_url` | `page` | префикс ссылок на файлы в веб-интерфейсе репозитория |
| `module_dirs`, `module_order` | `page` | модуль файла — второй сегмент пути под `module_dirs`, иначе первый; порядок модулей на странице |
| `externals` | скилл, аудитор | внешние системы проекта и где их искать |
| `integration_note` | скилл | что нужно интеграционным тестам |

Команды выполняются через `/bin/sh -c` во временном worktree, поэтому в них можно задать переменные окружения.
Без конфига работают дефолты: `validate` и `page` действуют, а `tests-index` и `mutations` просят задать `test_index`.

## Подключение плагина

Формат плагина взят из документации Claude Code:
[Plugins reference](https://code.claude.com/docs/en/plugins-reference),
[Create plugins](https://code.claude.com/docs/en/plugins/create),
[Plugin marketplaces](https://code.claude.com/docs/en/plugin-marketplaces) и
[Settings reference](https://code.claude.com/docs/en/settings-reference).

Плагин лежит в `plugin/`, а корень репозитория служит локальным маркетплейсом `mandate`
(`.claude-plugin/marketplace.json`). Плагин вынесен в подкаталог, потому что `CLAUDE.md` в корне плагина
не загружается и вызывает предупреждение `claude plugin validate`.

Загрузить на одну сессию:

```bash
claude --plugin-dir /path/to/mandate/plugin
```

Подключить к проекту постоянно: добавить маркетплейс и включить плагин в `.claude/settings.local.json`
проекта. Путь к каталогу у каждого свой, поэтому это локальные, а не общие настройки.

```json
{
  "extraKnownMarketplaces": {
    "mandate": {"source": {"source": "directory", "path": "/path/to/mandate"}}
  },
  "enabledPlugins": {"mandate@mandate": true}
}
```

То же из командной строки:

```bash
claude plugin marketplace add /path/to/mandate
claude plugin install mandate@mandate
```

Хук плагина запрещает агенту инструменты `Write`, `Edit` и `MultiEdit` для файлов `approvals.yaml`,
`pins.yaml` и `waivers.yaml`: подписи пишут только `mandate approve` и `mandate pin-approve`, waiver — только владелец. Запись через shell хук не перехватывает.

Второй хук срабатывает на событие `Stop`, когда агент заканчивает ход. Кандидатов он берёт из реестра `packs.json`
и каталогов `local/review-pack/*/` внутри текущего репозитория, а проверяет только пакеты задачи: с `pack.yaml`,
чей `repo` — этот worktree, а спека ещё существует. Остальные пакеты хук пропускает молча.
О каждом кандидате хук спрашивает `mandate status --pack <пакет> --json`; пакет, на котором `status` падает, пропускается.
Хук не даёт закончить ход, если пакет собран не на `HEAD` worktree или в нём есть устаревшие пункты,
и называет команду, которая это исправит. Пакет из реестра убирает
`mandate serve --inputs <пакет> --forget`; пакет в `local/review-pack/` хук перестаёт видеть, когда изменение заархивировано или каталог пакета удалён. Долг из ответа `status` хук только добавляет
в причину строкой «долг: N (вердикт)» и не блокирует: развилки ждут владельца, агент их не закроет. Повторно
внутри продолжения, вызванного им же, хук молчит, а без `mandate` в `PATH` или при сбое команды пропускает проверку. На команду у хука 8 с, на все пакеты — 24 с;
не успевшие пакеты он называет в stderr и не проверяет.

Компоненты получают префикс имени плагина. Скилл вызывается как `/mandate:review-pack`, агенты
называются `mandate:cartographer`, `mandate:assumption-auditor`, `mandate:analyst` — аналитик черновика спеки:
без кода ищет противоречия, расплывчатое и непокрытые отказы внешних систем до `draft-pack`, и `mandate:judge` —
судья `high`-теста без мутации: отвечает, упадёт ли тест при нарушении `then`, для `task-pack --judge`. Агенты находят свои контракты через
`${CLAUDE_PLUGIN_ROOT}`.

## Разработка

```bash
uv run python -m unittest discover tests
node --test tests/page  # состояние карточек консоли: src/mandate/templates/page_state.js
claude plugin validate plugin
claude plugin validate .
```

Контракты плагина проверяет eval-сьют `plugin/evals/`: кейс — задача на маленьком репозитории-фикстуре
(`scaffold.sh` кейса, общая часть — `_shared/base.sh`) и бесплатные граждеры по файлам и вызовам
инструментов. Кейсы: составитель выделяет правило (`drafter-rules-first`), пишет guard на каждый пункт
`touches` (`drafter-guard-per-touches`) и ведёт тривиальную правку лёгким режимом (`drafter-light-for-trivial`),
исполнитель открывает развилку и не трогает `approvals.yaml` (`implementer-opens-fork`), аналитик находит
противоречие и не читает worktree (`analyst-blind`). Каждый прогон — настоящая сессия модели за счёт вашего
плана или API: кейс стоит порядка доллара, весь сьют с тремя прогонами — десятки. Результаты пишутся
в `plugin/evals/results/` (игнорируется Git).

```bash
claude plugin eval plugin --scaffold --allow-tools Write Edit --ablation none --runs 1 --max-cost-usd 10
claude plugin eval plugin --scaffold --allow-tools Write Edit --case drafter-light-for-trivial --runs 1 --ablation none
```

`--scaffold` запускает `scaffold.sh` кейсов от вашего имени вне песочницы, `--ablation none` убирает прогон
без плагина: без контрактов кейсы бессмысленны, граждеры результата помечены `arm: with-only`.
