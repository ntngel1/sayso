#!/usr/bin/env bash
source "$(dirname "$0")/../_shared/base.sh"
cat > spec/changes/KO-1/change.yaml <<'YAML'
task: KO-1
base: HEAD
goal: Покупатель получает письмо с причиной, когда возврат барного заказа отклонён
non_goals:
  - Изменение текстов писем об успешном возврате
touches:
  - "bar-orders: возврат собранного заказа по-прежнему отклоняется с order_in_progress"
  - "bar-orders: письмо об успешном возврате не меняется"
repos: [shop]
YAML
commit_base
