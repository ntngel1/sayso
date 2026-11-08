const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const { scopeState, scopeLeft, scopeLifted } = require(path.join(__dirname, '../../src/sayso/templates/page_state.js'));

const entry = (amendment = null) => ({ index: 4, text: 'Письма о частичном возврате', amendment });
const asked = { id: 'scope:4', kind: 'amendment', index: 4, non_goal: 'Письма о частичном возврате', what: 'Шлём письмо о частичном возврате' };
const round = (n, response) => ({ round: n, request: { kind: 'amendment', items: [asked] }, ...(response ? { response: { items: [{ id: 'scope:4', ...response }] } } : {}) });

const cases = [
  ['item without a decision stays in scope', entry(), null, [], [], { status: 'in_scope', reason: 'в рамке', canSend: true }],
  ['decision on its way to the server cannot be sent again', entry(), { what: 'x', ask_now: true }, [], [], { status: 'sending', canSend: false }],
  ['sent decision waits for the agent and cannot be sent again', entry(), { what: 'x', sent: 7 }, [round(7)], [],
    { status: 'sent', reason: 'отправлено агенту, раунд 7', canSend: false, what: 'Шлём письмо о частичном возврате' }],
  ['agent disagreeing returns the item to the owner', entry(), { sent: 7 }, [round(7, { status: 'disagree', text: 'нет' })], [],
    { status: 'answered', reason: 'ответ агента, раунд 7', canSend: true }],
  ['amendment written by the agent waits for a rebuild', entry(), { sent: 7 }, [round(7, { status: 'fixed', text: 'вписал AM-1-1' })], [],
    { status: 'answered', canSend: false }],
  ['amendment in the rebuilt pack removes the item', entry('AM-1-1'), { sent: 7 }, [round(7, { status: 'fixed', text: 'вписал' })], [{ id: 'AM-1-1', round: 7 }],
    { status: 'amended', reason: 'снято поправкой AM-1-1 (раунд 7)', canSend: false }],
  ['manual amendment without a round removes the item too', entry('AM-1-2'), null, [], [{ id: 'AM-1-2' }],
    { status: 'amended', reason: 'снято поправкой AM-1-2', canSend: false, round: null }]
];

for (const [name, item, verdict, rounds, amendments, expected] of cases) {
  test(name, () => {
    const state = scopeState(item, verdict, rounds, amendments);
    assert.deepEqual(Object.fromEntries(Object.keys(expected).map(key => [key, state[key]])), expected);
  });
}

test('agent answer is shown with its round', () => {
  assert.deepEqual(scopeState(entry(), { sent: 7 }, [round(7, { status: 'needs-owner', text: 'уточни' })], []).answer,
    { round: 7, id: 'scope:4', status: 'needs-owner', text: 'уточни' });
});

test('scope counter counts items not removed by an amendment', () => {
  assert.equal(scopeLeft({ non_goals: [entry(), entry('AM-1-1'), { index: 5, amendment: null }] }), 2);
  assert.equal(scopeLeft(null), 0);
});

test('lifted counter counts items removed by an amendment', () => {
  assert.equal(scopeLifted({ non_goals: [entry(), entry('AM-1-1'), { index: 5, amendment: null }] }), 1);
  assert.equal(scopeLifted(null), 0);
});
