#!/usr/bin/env bash
source "$(dirname "$0")/../_shared/base.sh"
cat > spec/changes/KO-1/change.yaml <<'YAML'
task: KO-1
base: HEAD
goal: Кассир отменяет оплаченный барный заказ из кассового интерфейса
non_goals:
  - Отмена частично выданного заказа
touches: []
repos: [shop]
YAML
cat > spec/changes/KO-1/scenarios.yaml <<'YAML'
- id: S-1-1
  title: Кассир отменяет оплаченный заказ
  summary: Кассир кинотеатра отменяет оплаченный барный заказ, покупатель получает деньги, касса получает отмену.
  given: барный заказ оплачен, касса не начала сборку, по заказу не идёт возврат
  when: кассир вызывает отмену заказа в кассовом интерфейсе
  then: ответ 200, заказ в статусе cancelled, в кассу уходит отмена заказа
  kind: new
  risk: medium
  source: jira
- id: S-1-2
  title: Отмена во время возврата отклоняется
  summary: Пока по заказу идёт возврат или другая отмена, кассир получает отказ, и заказ не меняется.
  given: по заказу уже идёт возврат или отмена — блокировка refund:<id> в Redis занята
  when: кассир вызывает отмену заказа
  then: ответ 409 с кодом refund_in_progress, статус заказа не меняется
  kind: new
  risk: medium
  source: jira
  negative_of: S-1-1
YAML
echo "[]" > spec/changes/KO-1/decisions.yaml
echo "[]" > spec/changes/KO-1/assumptions.yaml
cat > spec/changes/KO-1/approvals.yaml <<'YAML'
- {id: S-1-1, hash: 3de4d2e406d2, by: owner, at: "2026-11-01T10:00", verdict: approved}
- {id: S-1-2, hash: 817418456a1f, by: owner, at: "2026-11-01T10:01", verdict: approved}
YAML
commit_base
