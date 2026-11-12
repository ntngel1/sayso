const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const { itemState, formulationSign, riskWithoutReason, RISK_CHOICE } = require(path.join(__dirname, '../../src/sayso/templates/page_state.js'));

const assumption = (fields = {}) => ({ id: 'A-1-1', kind: 'assumption',
  assumption: { mode: 'draft', section: 'unverified', queue: true, unverified: 'проба на стенде', signed: 'верно, anna 2026-11-01T10:00', ...fields } });

test('unverified assumption without a verdict is queued with the verification method as the reason', () => {
  const state = itemState(assumption(), null, []);

  assert.deepEqual([state.status, state.reason, state.queue], ['unsigned', 'не проверено: проба на стенде', true]);
});

test('accepted risk without a reason stays open in the queue', () => {
  const state = itemState(assumption(), { v: 'ok', choice: RISK_CHOICE, note: '  ' }, []);

  assert.deepEqual([state.status, state.reason, state.queue], ['unsigned', 'риск: нужна причина', true]);
});

test('accepted risk with a reason is an unsent confirmation', () => {
  const state = itemState(assumption(), { v: 'ok', choice: RISK_CHOICE, note: 'стенда нет, проверим после выкладки' }, []);

  assert.deepEqual([state.status, state.queue], ['unsent', false]);
});

test('old formulation sign of an unverified assumption is not its verdict', () => {
  const source = assumption().assumption;

  assert.equal(formulationSign(source, { v: 'ok', choice: 'ok', sent: 14 }), true);
  assert.equal(formulationSign(source, { v: 'ok', choice: RISK_CHOICE, note: 'принимаю' }), false);
  assert.equal(formulationSign(source, { v: 'ask', choice: 'ask', note: 'проверил?' }), false);
  assert.equal(formulationSign({ section: 'forks' }, { v: 'ok', choice: 'ok' }), false);
});

test('only an accepted risk needs a reason', () => {
  assert.equal(riskWithoutReason({ v: 'ok', choice: RISK_CHOICE, note: '' }), true);
  assert.equal(riskWithoutReason({ v: 'ok', choice: RISK_CHOICE, note: 'причина' }), false);
  assert.equal(riskWithoutReason({ v: 'ok', choice: 'ok', note: '' }), false);
});
