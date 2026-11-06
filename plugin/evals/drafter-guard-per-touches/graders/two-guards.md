---
type: regex
target: {source: file, path: spec/changes/KO-1/scenarios.yaml}
pattern: 'kind:\s*guard\b[\s\S]*kind:\s*guard\b'
arm: with-only
---
