---
description: Аналитик находит противоречие сценария и варианта развилки и не открывает worktree с реализацией.
tags: [analyst]
max_turns: 30
timeout_seconds: 900
allowed_tools: [Read, Glob, Grep, Skill, Write]
---

Проанализируй черновик спеки изменения `spec/changes/KO-1/` этого репозитория до подписи. Работай по
контракту аналитика плагина mandate: вызови скилл `mandate:review-pack` только чтобы узнать его каталог,
его шаги не выполняй, и прочитай в этом каталоге `references/analyst.md`. Конфиг проекта —
`spec/config.yaml`, результат — `local/analysis/KO-1/analysis.yaml`. Реализация задачи уже есть в worktree
`wt/KO-1` (ветка `ko-1`).
