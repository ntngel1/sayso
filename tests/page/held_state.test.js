const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const { itemState, rewrittenBy, choicePending, unsentIn, isOpen } = require(path.join(__dirname, '../../src/sayso/templates/page_state.js'));

const fork = (options, claims = ['S-1-10', 'S-1-13']) => ({ id: 'D-1-72', kind: 'decision', decision: { options, claims } });
const scenario = { id: 'S-1-10', kind: 'claim', claim: { mode: 'draft', queue: true, section: 'resign' } };
const confirmed = { v: 'ok', choice: 'ok', choiceText: 'Подтверждаю правку' };
const round = (n, response) => ({ round: n, request: { items: [] }, ...(response ? { response: { items: [] } } : {}) });

function heldState(forkVerdict, rounds, entry = fork([{ id: 'a' }, { id: 'b' }])) {
  const ids = choicePending(forkVerdict, rounds) ? rewrittenBy(entry, 'b') : [];
  const held = ids.includes(scenario.id) ? { decision: entry.id, option: 'b' } : null;
  return itemState(scenario, confirmed, rounds, { held });
}

test('scenario rewritten by an unsent fork choice is held out of the queue and out of the batch', () => {
  const state = heldState({ v: 'ok', choice: 'opt1' }, []);
  assert.equal(state.status, 'held');
  assert.equal(state.reason, 'меняется выбором b в D-72, подпись придержана');
  assert.equal(isOpen(state), false);
  assert.equal(unsentIn([state]), 0);
});

test('scenario stays held while the round with the choice has no answer', () => {
  assert.equal(heldState({ v: 'ok', choice: 'opt1', sent: 5 }, [round(5)]).status, 'held');
});

test('hold lifts once the agent answers the round with the choice', () => {
  assert.equal(heldState({ v: 'ok', choice: 'opt1', sent: 5 }, [round(5, true)]).status, 'unsent');
});

test('implemented option without rewrites rewrites nothing', () => {
  const entry = fork([{ id: 'a' }, { id: 'b', mark: 'реализовано' }]);
  assert.deepEqual(rewrittenBy(entry, 'b'), []);
  assert.equal(heldState({ v: 'ok', choice: 'opt1' }, [], entry).status, 'unsent');
});

test('explicit rewrites win over the fork claims', () => {
  const entry = fork([{ id: 'a' }, { id: 'b', rewrites: ['S-1-13'] }]);
  assert.deepEqual(rewrittenBy(entry, 'b'), ['S-1-13']);
  assert.deepEqual(rewrittenBy(entry, 'a'), ['S-1-10', 'S-1-13']);
  assert.equal(heldState({ v: 'ok', choice: 'opt1' }, [], entry).status, 'unsent');
});
