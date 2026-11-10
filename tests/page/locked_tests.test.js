const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const { lockedTestsHint } = require(path.join(__dirname, '../../src/sayso/templates/page_state.js'));

const ITEMS = [{ id: 'pin:S-1-1', mode: 'pin', section: 'tests' }, { id: 'pin:S-1-2', mode: 'pin', section: 'tests' },
  { id: 'D-1-1', mode: 'draft', section: 'forks' }];
const LOCK = { tests_locked: true, open_forks: ['D-1-1', 'D-1-2'], open_reworks: [] };

test('no lock gives no hint', () => {
  assert.deepEqual(lockedTestsHint({ tests_locked: false, open_forks: [], open_reworks: [] }, ITEMS, {}), []);
});

test('lock with unsent choice on a fork asks to send it', () => {
  assert.deepEqual(lockedTestsHint(LOCK, ITEMS, { 'D-1-1': { v: 'ok', choice: 'a' }, 'pin:S-1-2': { v: 'ok' } }), [
    'Карточки тестов (1) откроются после подписи развилок: D-1-1, D-1-2',
    'Выбор по ним сделан, нажми «Отправить агенту»',
  ]);
});

test('lock without choice names forks and reworks only', () => {
  const lock = { ...LOCK, open_reworks: ['D-1-3'] };
  assert.deepEqual(lockedTestsHint(lock, ITEMS, { 'D-1-1': { v: 'ok', choice: 'a', sent: 2 } }), [
    'Карточки тестов (2) откроются после подписи развилок: D-1-1, D-1-2 и принятия переделок: D-1-3',
  ]);
});
