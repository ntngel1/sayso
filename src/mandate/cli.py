import importlib
import sys

COMMANDS = {
    "tests-index": ("mandate.tests_index", "индекс тестов изменённых спеков"),
    "validate": ("mandate.validate", "проверка пакета против проверяемого коммита и устаревшие пункты"),
    "page": ("mandate.page", "сборка страницы проверки"),
    "serve": ("mandate.serve", "общий локальный сервер проверок"),
    "rounds": ("mandate.rounds", "пачки замечаний: ожидание, захват, проверка ответа"),
    "mutations": ("mandate.mutations", "мутационная проверка правил тестами"),
    "mutations-plan": ("mandate.mutations_plan", "план мутаций из журнала исполнителя"),
    "triage": ("mandate.triage", "класс выжившей мутации: equivalent, diagnostic, runner или real"),
    "weakening": ("mandate.weakening", "ослабленные тесты по diff: удалённые файлы и тесты, выключенные тесты, удалённые ассерты"),
    "draft-pack": ("mandate.draft_pack", "черновик спеки в пакет консоли для подписи"),
    "approve": ("mandate.approvals", "подписи владельца по оценкам консоли в approvals.yaml, у пакета задачи — и в pins.yaml"),
    "pin-pack": ("mandate.pin_pack", "журнал исполнителя в пакет консоли: тест про сценарий"),
    "pin-approve": ("mandate.pins", "подписи «тест про это» по оценкам консоли в pins.yaml"),
    "timing": ("mandate.timing", "время между подписями по типам пунктов, при эксперименте — и по вариантам A/B"),
    "task-pack": ("mandate.task_pack", "один пакет консоли на задачу: развилки, тесты, переподписи и подписанная спека"),
    "archive": ("mandate.archive", "архивация изменения: подписанное — в spec/<capability>/, папка изменения удаляется"),
    "rebuild": ("mandate.rebuild", "пересборка пакета задачи и страницы по pack.yaml"),
    "questions": ("mandate.questions", "вопросы продукту по предварительным подписям"),
    "rebase-check": ("mandate.rebase_check", "пересечение черновика и ветки с коммитами master после базы"),
    "rebase-merge": ("mandate.rebase_merge", "результат проверки ребейза в черновик спеки"),
    "gate": ("mandate.gate", "долг решений изменения и вердикт pass | concerns | fail с кодом завершения"),
    "files": ("mandate.files", "файлы capability: что задел diff вне touches и какие правила действуют на файл"),
    "status": ("mandate.status", "состояние задачи: фаза, открытые развилки и переделки, пакет, долг и следующий шаг"),
}


def usage():
    width = max(map(len, COMMANDS))
    return "\n".join(["Использование: mandate <команда> [аргументы]", "",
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
    return module.main(argv[1:], prog=f"mandate {argv[0]}")


if __name__ == "__main__":
    sys.exit(main())
