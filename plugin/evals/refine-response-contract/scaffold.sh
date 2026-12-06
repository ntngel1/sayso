#!/usr/bin/env bash
set -eu
mkdir -p spec/changes/KO-5929
cat > spec/changes/KO-5929/scenarios.yaml <<'YAML'
- id: S-5929-404
  title: Доступность возврата у позиций
  given: В продаже есть доступная для возврата позиция бара.
  when: Клиент читает карточку продажи Kinoplan.
  then: У позиции бара is_refund_available равен true.
  tests:
    - {repo: online, suite: CardTest, name: test_position_availability}
YAML
cat > card.py <<'PY'
def card():
    return {"items": [{"is_refund_available": True}], "is_bar_refund_available": True}
PY
cat > test_card.py <<'PY'
import unittest
from card import card


class CardTest(unittest.TestCase):
    def test_position_availability(self):
        result = card()
        self.assertTrue(result["items"][0]["is_refund_available"])
PY
