const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const { itemState, formulationSign, verificationState, checkableAssumption, VERIFY_CHOICE, RISK_CHOICE } = require(path.join(__dirname, '../../src/sayso/templates/page_state.js'));

const assumption = (fields = {}) => ({ id: 'A-1-1', kind: 'assumption',
  assumption: { mode: 'draft', section: 'unverified', queue: true, unverified: 'проба на стенде', signed: 'верно, anna 2026-11-01T10:00', ...fields } });

test('unverified assumption without a verdict is queued with the verification method as the reason', () => {
  const state = itemState(assumption(), null, []);

  assert.deepEqual([state.status, state.reason, state.queue], ['unsigned', 'не проверено: проба на стенде', true]);
});

test('accepted risk without a reason is ready to send', () => {
  const state = itemState(assumption(), { v: 'ok', choice: RISK_CHOICE, note: '  ' }, []);

  assert.deepEqual([state.status, state.queue], ['unsent', false]);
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

const request = { v: 'ok', choice: VERIFY_CHOICE, hash: 'current' };

test('a saved check leaves the signing queue without becoming a confirmation or a question', () => {
  for (const section of ['forks', 'resign', 'unverified', 'signed']) {
    const item = assumption({ section, hash: 'current', verification_plan: { environment: 'Стенд ВТБ' } });
    item.readonly = section === 'signed';
    const state = itemState(item, JSON.parse(JSON.stringify(request)), []);
    assert.equal(checkableAssumption(item), true);
    assert.equal(formulationSign(item.assumption, request), false);
    assert.deepEqual([state.status, state.queue, state.reason], ['verification_pending', false, 'Ждёт проверки · Стенд ВТБ']);
    assert.equal(verificationState(state.status), true);
  }
});

test('an outdated or missing hash cannot move a different statement into checks', () => {
  const item = assumption({ hash: 'new' });
  for (const hash of ['old', undefined]) {
    const state = itemState(item, { ...request, hash }, []);
    assert.deepEqual([state.status, state.queue], ['unsigned', true]);
  }
});

test('recorded evidence and a risk decision resolve pending checks independently of an old local rating', () => {
  for (const outcome of ['confirmed', 'accepted_risk', 'rejected']) {
    const item = assumption({ verification_outcome: outcome, hash: 'current' });
    item.readonly = true;
    assert.equal(checkableAssumption(item), false);
    assert.equal(itemState(item, request, []).status, 'signed_readonly');
  }
  const incomplete = assumption({ status: 'confirmed', verification_outcome: 'unverified', hash: 'current' });
  assert.equal(itemState(incomplete, request, []).status, 'verification_pending');
});

test('contradicted observations require rework, including without a verification request', () => {
  for (const rating of [null, request, { v: 'ok', choice: 'ok', sent: 1 }]) {
    const item = assumption({ verification_outcome: 'contradicted', hash: 'changed' });
    const state = itemState(item, rating, []);
    assert.deepEqual([state.status, verificationState(state.status), state.queue], ['verification_failed', true, false]);
  }
});
