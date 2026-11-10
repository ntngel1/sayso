const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const { draftBanner, draftRef } = require(path.join(__dirname, '../../src/sayso/templates/page_state.js'));

const MOVED = { where: 'scenarios.yaml:S-6169-20', message: "retired.moved_to: 'S-6169-21', ожидается список сценариев" };
const SOURCE = { where: 'scenarios.yaml:S-6169-4', message: "источник 'review', допустимо: agent-proposal, jira" };

test('no draft or clean draft gives no banner', () => {
  assert.equal(draftBanner(null), null);
  assert.equal(draftBanner({ errors: [], total: 0, warnings: 3 }), null);
});

test('banner counts errors, shows the first one and lists all in the title', () => {
  assert.deepEqual(draftBanner({ errors: [MOVED, SOURCE], total: 2, warnings: 0 }), {
    text: "Черновик с ошибками: 2 · scenarios.yaml:S-6169-20: retired.moved_to: 'S-6169-21', ожидается список сценариев",
    title: `scenarios.yaml:S-6169-20: retired.moved_to: 'S-6169-21', ожидается список сценариев\nscenarios.yaml:S-6169-4: источник 'review', допустимо: agent-proposal, jira`,
  });
});

test('long first error is cut to 90 characters and errors beyond the first ten are counted', () => {
  const long = { where: 'scenarios.yaml:S-1-1', message: 'х'.repeat(200) };
  const banner = draftBanner({ errors: Array(14).fill(long), total: 14, warnings: 1 });
  assert.equal(banner.text, `Черновик с ошибками: 14 · ${`scenarios.yaml:S-1-1: ${'х'.repeat(200)}`.slice(0, 89)}…`);
  assert.equal(banner.title.split('\n').length, 11);
  assert.equal(banner.title.split('\n').at(-1), 'и ещё 4');
});

test('ref is the item id from where, file-level errors have none', () => {
  assert.equal(draftRef(MOVED), 'S-6169-20');
  assert.equal(draftRef({ where: 'decisions.yaml:D-7-1', message: '' }), 'D-7-1');
  assert.equal(draftRef({ where: 'change.yaml:AM-7-1', message: '' }), null);
  assert.equal(draftRef({ where: 'matrix-candidate.yaml', message: '' }), null);
});
