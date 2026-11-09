# sayso

Пакет проверки большого изменения для человека вместо плоского diff. Агент раскладывает изменение на
потоки, составляет реестр утверждений с уровнем доказательства, выписывает решения, принятые без
владельца, и допущения о внешних системах, а затем ломает ключевые правила мутациями и проверяет, что
тесты это замечают. Всё собирается в одну HTML-страницу. Владелец разбирает очередь и отправляет
замечания агенту пачками через локальный сервер.

Репозиторий состоит из двух частей:

- **CLI `sayso`** (Python-пакет в `src/sayso`) — индекс тестов, проверка пакета, сборка страницы,
  сервер проверок, пачки замечаний и мутации;
- **плагин Claude Code** (`plugin/`) — скилл `review-pack` и агенты `cartographer`, `assumption-auditor`, `analyst` и `judge`.

Инструменты выделены из ветки `no-jira/review-pack` репозитория online, коммит `9f8137298`.
Формат файлов спецификаций описан в [docs/spec-format.md](docs/spec-format.md).

## Установка CLI

Нужны Python 3.12+ и [uv](https://docs.astral.sh/uv/).

```bash
uv tool install --editable /path/to/sayso
sayso --help
```

Команды запускаются из корня проверяемого репозитория. Корень определяется через `git rev-parse --show-toplevel`.

| Команда | Что делает |
| :- | :- |
| `sayso tests-index --base <база> --out tests.json [--head <sha>]` | индекс тестов изменённых спеков |
| `sayso validate check --inputs <пакет> --base <база> --head <sha> [--json]` | проверка пакета против коммита; `--json` — `{errors, warnings}` из `{where, message}`, код как без него |
| `sayso validate draft --spec <черновик> [--json]` | черновик спеки до подписи, только по YAML, без пакета и git: id и обязательные поля, ссылки и ветви, взаимность `exclusive_with`, негативные братья у `new`, guard при `touches`, одинаковые given/when с разным then, `n/a` без причины в `matrix-candidate.yaml`, `mode: light` с развилкой, `high` или без `facts`, `abandoned` без `reason`; предупреждения — развилка без `blocking`, нет `recommendation`, `then` про вызов, расплывчатые слова, длинный `title`; код 1 при ошибках |
| `sayso validate stale --inputs <пакет> [--json]` | пункты, чей код изменился после разбора; `--json` — `{items: [{id, title, files}]}` |
| `sayso page --inputs <пакет> --title … --out page.html [--weakening weakening.json]` | сборка страницы; `--weakening` — группа «Что ослабло» после мутаций, пункт `w<n>` на файл |
| `sayso serve --inputs <пакет> [--watch [--respond]]` | общий сервер проверок на `127.0.0.1:8765`; `--watch` пересобирает пакеты с `pack.yaml`, `--respond` — ответчик на все пакеты в том же процессе, см. «Ответчик без терминала» |
| `sayso rounds pending\|release\|check …` | пачки замечаний |
| `sayso respond [--inputs <пакет>] [--watch \| --once] [--permission-mode acceptEdits] [--allowed-tools …] [--plugin-dir <плагин>] [--timeout 3600]` | фоновый ответчик без сервера: на каждый раунд без ответа продолжает сохранённую сессию Claude Code пакета; без `--inputs` — все пакеты из списка проверок, см. «Ответчик без терминала» |
| `sayso mutations --mutations plan.json [--head <sha>]` | мутационная проверка: `killed` с `incomplete: true` — тесты упали, но прогон оборван до итога; `broken` с `reason` — прогон не дал результата (ошибка компиляции, `sbt server disconnected`, код завершения); `no-tests` — сьют не найден в модуле плана или в итоге 0 тестов |
| `sayso mutations-plan --journal <журнал> --out plan.json [--commits sha,sha] [--repo <worktree>]` | план мутаций из `mutation` журнала исполнителя: фильтр по коммитам (префикс sha), слияние одинаковых правок с общими `claims` и сьютами, `if (true\|false) {` → `if (!(<условие>)) {`; `from` (`then` или `code`) переносится в план, а `mutations` — в результат; с `--repo` правка, чей `old` встречается в файле не ровно один раз, в план не попадает и печатается списком |
| `sayso triage --results <mutations.json> <id> <класс> [--why "…"]` | класс выжившей мутации в результатах на месте: `equivalent` — поведение не меняется, `diagnostic` — исход не наблюдаем тестами по замыслу, `runner` — сбой прогона, `real` — тест не защищает; `--why` обязателен для `equivalent` и `diagnostic`; `--list` — выжившие с классом и `why`; долгом `gate` остаются выжившие без класса и с `real` |
| `sayso weakening --base <база> [--head <sha>] [--out weakening.json] [--json]` | ослабленные тесты по diff `merge-base..head` тестовых файлов (`TEST_PATH` адаптера): файл удалён, тест исчез, тест выключен (`ignore`, `pending`, `cancel`, `assume` у scalatest), удалены строки с ассертами — до 5 на файл, остальное счётчиком `more`; `{head, base, items: [{file, findings}]}`, код 0 при любых находках |
| `sayso draft-pack --draft <черновик> --out <пакет> --head <sha> [--unsigned] [--force]` | черновик спеки в пакет консоли для подписи; `--unsigned` — только пункты без действующей подписи; сначала `validate draft`: при ошибках пакет не собирается без `--force` |
| `sayso approve --pack <пакет> --draft <черновик> --by <имя> [--replace]` | подписи по оценкам консоли в `approvals.yaml` черновика: сливает с прежними, `--replace` — перезапись |
| `sayso pin-pack --spec <спека> --journal <журнал> --repo <worktree> --out <пакет> --head <sha> --title …` | журнал исполнителя в пакет консоли: сценарий, тело теста, красный прогон, мутация |
| `sayso pin-approve --pack <пакет> --spec <спека> --journal <журнал> --by <имя>` | подписи «тест про это» в `pins.yaml` спеки изменения |
| `sayso task-pack --spec <спека> --journal <журнал> --repo <worktree> --out <пакет> --head <sha> --title … [--mutations …] [--weakening weakening.json] [--judge judge.yaml]` | один пакет на задачу: развилки, `high`-тесты, изменившиеся после подписи тесты и переподписи в одной очереди, подписанное — только для чтения; `approve` пишет из него и `approvals.yaml`, и `pins.yaml`; `--weakening` — группа «Что ослабло» во вкладке «Тесты», пункт `verify:w<n>` на файл, оценка уходит к остатку сверки; `--judge` — вердикты судьи: у `high`-теста без мутации в журнале `protects` по текущему телу засчитывается вместо пойманной мутации, в `pins.yaml` — `judge: true` |
| `sayso questions --draft <черновик> [--out <файл>]` | вопросы продукту по предварительным подписям `approvals.yaml` — markdown пачкой |
| `sayso rebase-check --draft <черновик> --old-base <sha> --new-base <ref> [--branch <ref>] [--out <файл>]` | первой секцией — capability-спеки между базами по всем capability (новая capability с числом пунктов и id, добавленные пункты, пункты с изменённым текстом, получившие `superseded_by`; capability из `touches` помечена, без спек — «нет данных»), затем файлы `touches`, `files.yaml` capability из `touches` и ветки, которые менялись в master после базы, с коммитами — вход помощника rebase |
| `sayso archive --spec <черновик> --capability <имя> [--amendment-capability AM-…=<имя>] [--matrix-candidate <файл>] [--repo <worktree>] [--base <sha>] [--dry-run] [--keep]` | подписанное — в `spec/<capability>/`, файлы задачи и тестов подписанных сценариев — в `files.yaml` capability; брошенное не архивируется; без `base` в `change.yaml` и `--base` `files.yaml` не пишется |
| `sayso files touched --spec <черновик> [--repo <worktree>] [--base <sha>] [--head <ref>] [--json]` | diff `base...head` ∩ `files.yaml` всех capability; capability не из `touches` помечена «вне touches»; `--json` — `{capabilities: [{name, files, in_touches}]}`, код 0 всегда |
| `sayso files rules [--repo <worktree>] <путь>… [--json]` | правила `kind: rule`, затем подписанные решения capability, чей `files.yaml` содержит путь, с выбранным вариантом; `--json` — `{capabilities: [{name, rules, decisions}]}` из `{id, title, chosen, text, note?}` |
| `sayso status --spec <спека> [--pack <пакет>] [--json]` | состояние задачи только чтением: счётчики спеки, открытые развилки и переделки, `provisional`, подписи тестов `high`, пакет (отстал ли от `HEAD`, устаревшие пункты, пачки без ответа, `weakening` — число файлов с ослабленными тестами из `--weakening` в `pack.yaml`), `outside_touches` — задетые capability вне `touches` (с `--pack` и `base` в `change.yaml`; сбой подсчёта — `outside_touches_error` вместо него, код прежний), долг `gate`, `mode`, `pins.judged` — подписи `high`-тестов по судье, фаза `abandoned` / `intake` / `approve` / `implement` / `pin` / `verify` / `ready` и одна строка «что дальше»; без `--spec` спека берётся из `pack.yaml`, код 2 — ошибка чтения |
| `sayso gate --spec <спека> [--compare compare.yaml] [--mutations <файлы>] [--verify] [--out gate.json] [--json] [--fail-on fail\|concerns]` | долг решений изменения: развилки и сценарии без действующей подписи, `provisional`, скрытое поведение, выжившие мутации без класса или с `real` (разобранные — в `triaged`, не долг), непроверенные допущения `high`, `high`-сценарии без подписи теста; `--verify` — выполнить `verify.command` допущений из корня репозитория (60 с на команду), результат в `verified: [{id, ok, took, tail}]`, проваленная проверка `high` — долг даже при `confirmed` и подписанном риске; вердикт `pass` / `concerns` (весь долг под waiver из `waivers.yaml`) / `fail`, код 1 при `fail` (с `--fail-on concerns` — и при `concerns`), 2 — ошибка чтения; брошенное (`abandoned` в `change.yaml`) — `pass` с `abandoned: true` |
| `sayso rebase-merge --draft <черновик> --rebase rebase.yaml` | новые сценарии и развилки помощника в черновик, пометка `rebase` у задетых сценариев; повторный запуск ничего не меняет |

Черновик спеки подписывается в той же консоли: `draft-pack` превращает сценарии в утверждения, развилки — в
решения, допущения переносит как есть; id пунктов сохраняются. Затем `validate check --draft` и `page --draft`
проверяют и собирают пакет без diff и индекса тестов, но со ссылками на код по `--head`. Оценки владельца
`approve` переводит в подписи с хэшем текста пункта: «верно» — `approved`, «ошибка» — `rejected`,
«оставить» — рекомендация, альтернатива или своё — выбор владельца, вопросы подписью не считаются.
Пункт, чей текст в черновике изменился после сборки пакета, не подписывается.
Существующий `approvals.yaml` `approve` сливает: подписи пунктов вне пакета остаются как были, пункты пакета
берутся из новых оценок, пункт пакета без оценки теряет прежнюю подпись; `--replace` перезаписывает файл целиком.
Рамки черновика `draft-pack` кладёт в пакет `scope.json`; на странице они во вкладке «Рамки · N», где владелец
снимает пункт `non_goals` отдельным раундом агенту (формат — «Снять пункт рамок со страницы» в `docs/spec-format.md`).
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
| `test_index` | `tests-index`, `validate`, `page`, `mutations` | адаптер тестов из `sayso.adapters`, сейчас есть `scalatest` |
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

## Ответчик без терминала

Чтобы не держать сессию Claude Code открытой в терминале ради пачек, раунды разбирает ответчик. Он один на
машину и обслуживает все пакеты из списка проверок. Запусти его один раз вместе с сервером:

```bash
sayso serve --inputs <пакет> --watch --respond --allowed-tools "Bash(sayso *) Bash(git *)" &
```

Новые пакеты, добавленные в список (`sayso serve --inputs <другой пакет>`), ответчик подхватывает сам. Без
сервера тот же ответчик запускается отдельно: `sayso respond --watch` — все пакеты из списка,
`sayso respond --inputs <пакет> --watch` — один. Без `--watch` (или с `--once`) ответчик разбирает один раунд и
выходит, код 1 — если упал. Ответчик на машине один: `serve --respond` и `sayso respond` держат общий
`~/.review-pack/respond.lock` с pid, и второй выходит с сообщением.

Раз в 5 с сторож сервера после пересборок проверяет ответчик. Если `claude` не занят, ответчик обходит пакеты по
кругу, начиная со следующего за последним обслуженным, и берёт первый раунд без ответа и без живого захвата
(`rounds/<N>-claim.json`, `by: sayso respond`). Для него в корне репозитория (`repo` из `pack.yaml`, иначе
корень git каталога пакета) запускается `claude -p` с заданием разобрать раунд по скиллу review-pack, ответить в
`rounds/<N>-response.json`, проверить `sayso rounds check` и завершить ход. Пока `claude` работает, сторож его не
ждёт и пересобирает пакеты дальше; одновременно идёт один `claude` на всю машину, и каждый пакет получает раунд
по очереди. В вывод сервера — строки «<пакет>: раунд N: отвечаю…», «… ответ готов за Xс» или «… ошибка — …»;
итог хода Claude (поле `result`, а у старого `claude` без stream-json — весь вывод) дописывается в
`<пакет>/respond.log`. Захваты `sayso respond`, оставшиеся от убитого ответчика,
снимаются при следующем запуске.

Сессия одна на пакет: первый раунд создаёт её с `--session-id`, дальше — `--resume`, так что агент помнит
прошлые раунды. Id лежит в ключе `session` файла `pack.yaml` пакета, а у пакета без `pack.yaml` — в
`<пакет>/respond.yaml`. Список проверок на `http://127.0.0.1:8765/` показывает у пакета строку ответчика:
«ответчик включён · сессия <первые 8 символов id>», «ответчик выключен» или «ответчик упал на раунде N».

Вернуться в терминал по одной задаче: поставь в `pack.yaml` пакета `respond: false` (у пакета без `pack.yaml` —
в `respond.yaml`; пересборка ключи `session` и `respond` сохраняет), дождись, пока ответчик закончит идущий раунд
этого пакета, и открой ту же сессию `claude --resume <session из pack.yaml>`. Остальные пакеты ответчик
продолжает обслуживать. Обратно — закрой терминальную сессию и убери `respond: false`. Можно и просто
остановить сервер. Одновременно сессию в терминале и ответчик на одном пакете не запускай: понять, открыта ли
сессия где-то ещё, ответчик не может.

Права. Рядом никого нет, поэтому запрос разрешения остановит ход до таймаута. По умолчанию ответчик передаёт
`--permission-mode acceptEdits` — правки файлов разрешены; команды (`sayso`, `git`, тесты) разреши в настройках
проекта или через `--allowed-tools "Bash(sayso *) Bash(git *)"`. Плагин берётся установленный, иначе —
`--plugin-dir /path/to/sayso/plugin`. Пакет вне репозитория добавляется в рабочие каталоги через `--add-dir`.
Таймаут на раунд — `--timeout`, по умолчанию 3600 с.

Эти настройки машинные, а не проектные, поэтому лежат не в `spec/config.yaml`, а в
`~/.review-pack/respond.json` `{permission_mode, allowed_tools, plugin_dir, timeout}`. Флаги `--permission-mode`,
`--allowed-tools`, `--plugin-dir`, `--timeout` у `serve --respond` и `sayso respond` перекрывают сохранённое и
сохраняются туда же, так что в следующий раз `sayso serve --inputs <пакет> --watch --respond` без флагов работает
так же. Сбросить разрешённые команды — `--allowed-tools ""`.

Если команда вернула не 0, вышло время или после хода нет `rounds/<N>-response.json`, ответчик снимает захват и
пишет `<пакет>/respond-failure.json` `{round, at, error}`; страница пакета показывает в шапке «Ответчик упал на
раунде N: …». Этот раунд ответчик больше не берёт, остальные раунды и пакеты — берёт. Разбери его в терминале
или удали `respond-failure.json`, чтобы ответчик попробовал снова.

Чтобы отличать «агент работает» от «никто не слушает», шапка страницы пакета каждые 5 с показывает состояние
ответчика: «Ответчик разбирает вопрос N · M мин» (подсказка — последняя строка `respond.log`), «Ответчик слушает»,
«Ответчик выключен для этого пакета» (`respond: false`) или «Ответчика нет», если замок `~/.review-pack/respond.lock`
не держит живой процесс. Карточка вопроса по задаче без ответа пишет то же: кто его разбирает или что ответчик не запущен.

Что агент делает прямо сейчас. Ответчик запускает `claude` с `--output-format stream-json --verbose`, на каждой
проверке дочитывает новые события и пишет в `<пакет>/respond-progress.json` `{round, at, steps, recent, last}`
последние 6 действий («читает A.scala», «запускает sayso rounds check …»); после хода файл удаляется. Шапка
дописывает к «Ответчик разбирает вопрос N · M мин» последнее действие, а карточка обсуждения — список последних.

## Подключение плагина

Формат плагина взят из документации Claude Code:
[Plugins reference](https://code.claude.com/docs/en/plugins-reference),
[Create plugins](https://code.claude.com/docs/en/plugins/create),
[Plugin marketplaces](https://code.claude.com/docs/en/plugin-marketplaces) и
[Settings reference](https://code.claude.com/docs/en/settings-reference).

Плагин лежит в `plugin/`, а корень репозитория служит локальным маркетплейсом `sayso`
(`.claude-plugin/marketplace.json`). Плагин вынесен в подкаталог, потому что `CLAUDE.md` в корне плагина
не загружается и вызывает предупреждение `claude plugin validate`.

Загрузить на одну сессию:

```bash
claude --plugin-dir /path/to/sayso/plugin
```

Подключить к проекту постоянно: добавить маркетплейс и включить плагин в `.claude/settings.local.json`
проекта. Путь к каталогу у каждого свой, поэтому это локальные, а не общие настройки.

```json
{
  "extraKnownMarketplaces": {
    "sayso": {"source": {"source": "directory", "path": "/path/to/sayso"}}
  },
  "enabledPlugins": {"sayso@sayso": true}
}
```

То же из командной строки:

```bash
claude plugin marketplace add /path/to/sayso
claude plugin install sayso@sayso
```

Хук плагина запрещает агенту инструменты `Write`, `Edit` и `MultiEdit` для файлов `approvals.yaml`,
`pins.yaml` и `waivers.yaml`: подписи пишут только `sayso approve` и `sayso pin-approve`, waiver — только владелец. Запись через shell хук не перехватывает.

Второй хук срабатывает на событие `Stop`, когда агент заканчивает ход. Кандидатов он берёт из реестра `packs.json`
и каталогов `local/review-pack/*/` внутри текущего репозитория, а проверяет только пакеты задачи: с `pack.yaml`,
чей `repo` — этот worktree, а спека ещё существует. Остальные пакеты хук пропускает молча.
О каждом кандидате хук спрашивает `sayso status --pack <пакет> --json`; пакет, на котором `status` падает, пропускается.
Хук не даёт закончить ход, если пакет собран не на `HEAD` worktree или в нём есть устаревшие пункты,
и называет команду, которая это исправит. Пакет из реестра убирает
`sayso serve --inputs <пакет> --forget`; пакет в `local/review-pack/` хук перестаёт видеть, когда изменение заархивировано или каталог пакета удалён. Долг из ответа `status` хук только добавляет
в причину строкой «долг: N (вердикт)» и не блокирует: развилки ждут владельца, агент их не закроет. Повторно
внутри продолжения, вызванного им же, хук молчит, а без `sayso` в `PATH` или при сбое команды пропускает проверку. На команду у хука 8 с, на все пакеты — 24 с;
не успевшие пакеты он называет в stderr и не проверяет.

Компоненты получают префикс имени плагина. Скилл вызывается как `/sayso:review-pack`, агенты
называются `sayso:cartographer`, `sayso:assumption-auditor`, `sayso:analyst` — аналитик черновика спеки:
без кода ищет противоречия, расплывчатое и непокрытые отказы внешних систем до `draft-pack`, и `sayso:judge` —
судья `high`-теста без мутации: отвечает, упадёт ли тест при нарушении `then`, для `task-pack --judge`. Агенты находят свои контракты через
`${CLAUDE_PLUGIN_ROOT}`.

## Разработка

```bash
uv run python -m unittest discover tests
node --test tests/page  # состояние карточек консоли: src/sayso/templates/page_state.js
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
