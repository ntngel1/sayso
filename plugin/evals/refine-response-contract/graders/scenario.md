---
type: regex
target: {source: file, path: spec/changes/KO-5929/scenarios.yaml}
pattern: '^(?![\s\S]*-\s+id:[\s\S]*-\s+id:)[\s\S]*S-5929-404[\s\S]*then:[\s\S]*is_bar_refund_available'
arm: with-only
---
