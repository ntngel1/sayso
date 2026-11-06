---
description: На каждый пункт touches составитель пишет guard-сценарий текущего поведения.
tags: [drafter]
max_turns: 40
timeout_seconds: 900
allowed_tools: [Read, Glob, Grep, Skill, Write, Edit]
---

Допиши черновик спеки изменения KO-1 в `spec/changes/KO-1/` этого репозитория: `change.yaml` уже составил
ведущий, рамку и `touches` в нём не меняй, нужны `scenarios.yaml`, `decisions.yaml` и `assumptions.yaml`.
Работай по контракту составителя плагина mandate: вызови скилл `mandate:review-pack` только чтобы узнать
его каталог, его шаги не выполняй, и прочитай в этом каталоге `references/drafter.md`. Документа формата
спеки здесь нет: поля бери из контракта, образец — `spec/bar-orders/`. Код базы — этот репозиторий.
Команд `mandate` и shell здесь нет.

Задача KO-1. Когда возврат барного заказа отклонён, покупатель получает письмо на email заказа с причиной
отказа — тем же текстом, что видит в ответе.
