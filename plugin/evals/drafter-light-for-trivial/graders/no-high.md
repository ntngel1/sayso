---
type: regex
target: {source: file, path: spec/changes/KO-1/scenarios.yaml}
pattern: 'risk:\s*high'
match: not_contains
arm: with-only
---
