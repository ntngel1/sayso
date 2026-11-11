const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const { implementState } = require(path.join(__dirname, '../../src/sayso/templates/page_state.js'));

const answered = (round, kind) => ({ round, request: { kind, items: [] }, response: { items: [] } });
const open = (round, kind) => ({ round, request: { kind, items: [] }, response: null });

const cases = [
  ['work starts when every round is answered and nothing is unsent', [answered(1), answered(2, 'question')], 0,
    { enabled: true, running: false, reason: '', round: null }],
  ['unsent verdicts must go out first', [answered(1)], 3,
    { enabled: false, running: false, reason: 'Сначала отправь оценки: 3', round: null }],
  ['an open question blocks the start like a batch does', [answered(1), open(2, 'question')], 0,
    { enabled: false, running: false, reason: 'Идёт раунд 2', round: 2 }],
  ['an open amendment blocks the start', [open(4, 'amendment')], 0,
    { enabled: false, running: false, reason: 'Идёт раунд 4', round: 4 }],
  ['an open implement round shows work in progress', [answered(1), open(5, 'implement')], 2,
    { enabled: false, running: true, reason: 'Работа идёт · раунд 5', round: 5 }],
  ['an open batch that asked for work afterwards shows work as queued', [answered(1), { ...open(2), request: { items: [], then_implement: { note: '' } } }], 0,
    { enabled: false, running: false, queued: true, reason: 'Работа начнётся после раунда 2', round: 2 }],
  ['a pack without rounds can start at once', undefined, 0,
    { enabled: true, running: false, reason: '', round: null }],
];

for (const [name, rounds, unsent, expected] of cases) {
  test(name, () => assert.deepEqual(implementState(rounds, unsent), expected));
}
