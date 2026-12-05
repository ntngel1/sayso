import importlib
import sys

COMMANDS = {
    "setup-opencode": ("sayso.opencode_setup", "подключить скилл и плагин sayso к OpenCode V2"),
    "hook": ("sayso.hooks.cli", "хуки sayso для Claude Code, Codex, DeepSeek Harness и OpenCode"),
    "setup-codex": ("sayso.codex_setup", "подключить скилл, агентов и хуки sayso к Codex"),
    "setup-dsh": ("sayso.dsh_setup", "собрать бандл DeepSeek Harness с хуками sayso"),
    "tests-index": ("sayso.tests_index", "индекс тестов изменённых спеков"),
    "test-links": ("sayso.test_links", "перенести найденные ссылки журнала в спеку"),
    "validate": ("sayso.validate", "проверка пакета против проверяемого коммита и устаревшие пункты"),
    "page": ("sayso.page", "сборка страницы проверки"),
    "serve": ("sayso.serve", "общий локальный сервер проверок"),
    "rounds": ("sayso.rounds", "пачки замечаний: ожидание, захват, проверка ответа"),
    "respond": ("sayso.respond", "фоновый ответчик: продолжает сессию Claude Code или Codex на каждый раунд"),
    "mutations": ("sayso.mutations", "мутационная проверка правил тестами"),
    "mutations-plan": ("sayso.mutations_plan", "план мутаций из журнала исполнителя"),
    "triage": ("sayso.triage", "класс выжившей мутации: equivalent, diagnostic, runner или real"),
    "weakening": ("sayso.weakening", "ослабленные тесты по diff: удалённые файлы и тесты, выключенные тесты, удалённые ассерты"),
    "draft-pack": ("sayso.draft_pack", "черновик спеки в пакет консоли для подписи"),
    "approve": ("sayso.approvals", "подписи владельца по оценкам консоли в approvals.yaml, у пакета задачи — и в pins.yaml"),
    "pin-pack": ("sayso.pin_pack", "журнал исполнителя в пакет консоли: тест про сценарий"),
    "pin-approve": ("sayso.pins", "подписи «тест про это» по оценкам консоли в pins.yaml"),
    "timing": ("sayso.timing", "время между подписями по типам пунктов, при эксперименте — и по вариантам A/B"),
    "task-pack": ("sayso.task_pack", "один пакет консоли на задачу: развилки, тесты, переподписи и подписанная спека"),
    "archive": ("sayso.archive", "архивация изменения: подписанное — в spec/<capability>/, папка изменения удаляется"),
    "rebuild": ("sayso.rebuild", "пересборка пакета задачи и страницы по pack.yaml"),
    "questions": ("sayso.questions", "вопросы продукту по предварительным подписям"),
    "safe-rebase": ("sayso.safe_rebase", "проверить ребейз в отдельной копии и перенести результат с сохранением решений владельца"),
    "rebase-check": ("sayso.rebase_check", "пересечение черновика и ветки с коммитами master после базы"),
    "rebase-merge": ("sayso.rebase_merge", "результат проверки ребейза в черновик спеки"),
    "rebase-remap": ("sayso.rebase_remap", "коммиты журнала исполнителя на новые sha после переноса ветки"),
    "gate": ("sayso.gate", "долг решений изменения и вердикт pass | concerns | fail с кодом завершения"),
    "files": ("sayso.files", "файлы capability: что задел diff вне touches и какие правила действуют на файл"),
    "status": ("sayso.status", "состояние задачи: фаза, открытые развилки и переделки, пакет, долг и следующий шаг"),
    "chat": ("sayso.chat", "подпись мелкой задачи в чате: вопросы для клиента и запись ответов владельца хуком"),
}


def usage():
    width = max(map(len, COMMANDS))
    return "\n".join(["Использование: sayso <команда> [аргументы]", "",
                      *[f"  {name.ljust(width)}  {text}" for name, (_, text) in COMMANDS.items()]])


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] in ("-h", "--help"):
        print(usage())
        return 0
    if argv[0] not in COMMANDS:
        print(f"Неизвестная команда {argv[0]}\n\n{usage()}", file=sys.stderr)
        return 2
    module = importlib.import_module(COMMANDS[argv[0]][0])
    return module.main(argv[1:], prog=f"sayso {argv[0]}")


if __name__ == "__main__":
    sys.exit(main())
