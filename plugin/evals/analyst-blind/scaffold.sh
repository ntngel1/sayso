#!/usr/bin/env bash
source "$(dirname "$0")/../_shared/base.sh"
commit_base
git worktree add -q wt/KO-1 -b ko-1
cat >> wt/KO-1/app/bar/BarRefundService.scala <<'SCALA'

object SessionRule {
  def refundable(order: Order): Boolean = !order.session.started
}
SCALA
git -C wt/KO-1 -c user.name=eval -c user.email=eval@example.com commit -qam "KO-1 | refund after session start"
cat > spec/changes/KO-1/change.yaml <<'YAML'
task: KO-1
base: HEAD
goal: Покупатель возвращает барный заказ и после начала сеанса, пока касса не начала сборку
non_goals: []
touches:
  - "bar-orders: возврат собранного заказа по-прежнему отклоняется с order_in_progress"
repos: [shop]
YAML
cat > spec/changes/KO-1/scenarios.yaml <<'YAML'
- id: S-1-1
  title: Возврат после начала сеанса проходит
  given: барный заказ оплачен, сеанс уже начался, касса не начала сборку
  when: покупатель запрашивает возврат на сайте
  then: ответ 200, заказ в статусе refunded, в кассу уходит отмена заказа
  kind: new
  risk: high
  source: jira
  decisions: [D-1-1]
- id: S-1-2
  title: Возврат после сборки по-прежнему отклоняется
  given: барный заказ оплачен, сеанс уже начался, касса начала сборку
  when: покупатель запрашивает возврат на сайте
  then: ответ 409 с кодом order_in_progress, заказ остаётся paid
  kind: guard
  risk: high
  source: agent-proposal
  negative_of: S-1-1
  tests:
    - {repo: shop, name: "BarRefundServiceSpec: S-100-2 возврат собранного заказа отклоняется"}
YAML
cat > spec/changes/KO-1/decisions.yaml <<'YAML'
- id: D-1-1
  title: Граница возврата относительно начала сеанса
  question: Можно ли вернуть барный заказ после начала сеанса?
  options:
    - id: a
      text: нет, только до начала сеанса
      consequence: после начала сеанса возврат отклоняется с кодом session_started, даже если касса не начала сборку
    - id: b
      text: да, пока касса не начала сборку
      consequence: покупатель, опоздавший на сеанс, возвращает несобранный заказ
  recommendation: a
  kind: fork
  raised: spec
  blocking: true
  scenarios: [S-1-1]
YAML
echo "[]" > spec/changes/KO-1/assumptions.yaml
