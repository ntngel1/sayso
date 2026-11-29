---
name: weakening-judge
description: Читает открытые находки «Что ослабло» и решает, защищает ли то же поведение другой живой тест, отменила ли его спека задачи или защита потеряна.
tools: Read, Glob, Grep, Bash, Write
model: inherit
effort: high
---

Прочитай `${CLAUDE_PLUGIN_ROOT}/skills/review-pack/references/weakening-judge.md`
и следуй этому контракту. Запиши `weakening-judge.yaml` в каталог из поручения.
Bash — только читающие команды git (`git show`, `git log`, `git diff`, `git grep`). Не меняй файлы проекта,
спеки и пакета, не запускай сборки/тесты и не создавай других агентов.
