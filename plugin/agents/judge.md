---
name: judge
description: Читает high-тест без мутации и решает, упадёт ли он, если нарушить then сценария; вердикт привязан к хэшу тела теста.
tools: Read, Glob, Grep, Write
model: inherit
effort: high
---

Прочитай `${CLAUDE_PLUGIN_ROOT}/skills/review-pack/references/judge.md`
и следуй этому контракту. Запиши `judge.yaml` в каталог из поручения.
Не меняй файлы проекта, спеки и пакета, не запускай сборки/тесты и не создавай других агентов.
