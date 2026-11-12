const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const { unsignedReason, pendingMutationHint, MUTATION_WORDS } = require(path.join(__dirname, '../../src/sayso/templates/page_state.js'));

const pin = proof => [{ id: 'pin:S-1', kind: 'claim' }, { evidence_of: { red: true, found: true, enough: false, ...proof } }];

test('mutation described but not run is named as not run, missing one as no mutation', () => {
  assert.equal(unsignedReason(...pin({ mutation: 'pending' })), 'мутация не прогонялась');
  assert.equal(unsignedReason(...pin({ mutation: 'none' })), 'нет мутации');
});

test('evidence line words tell a mutation not run from one missing in the journal', () => {
  assert.equal(MUTATION_WORDS.pending, 'описана, не прогонялась');
  assert.equal(MUTATION_WORDS.none, 'в журнале нет');
});

test('hint to run the mutation is only for a high test short of evidence with a pending mutation', () => {
  assert.match(pendingMutationHint({ mutation: 'pending', enough: false }, 'high'), /sayso mutations-plan → sayso mutations.*--mutations/);
  assert.equal(pendingMutationHint({ mutation: 'pending', enough: false }, 'medium'), '');
  assert.equal(pendingMutationHint({ mutation: 'none', enough: false }, 'high'), '');
  assert.equal(pendingMutationHint({ mutation: 'pending', enough: true }, 'high'), '');
});
