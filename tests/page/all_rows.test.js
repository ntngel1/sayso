const { test } = require('node:test');
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const vm = require('node:vm');

test('All shows replies and outstanding questions first without changing signature queue order', () => {
  const template = readFileSync(join(__dirname, '../../src/sayso/templates/page_template.html'), 'utf8');
  const entries = [
    { id: 'signed', status: 'signed_readonly' }, { id: 'old', status: 'awaiting_answer', round: 3 },
    { id: 'sign', status: 'unsigned', queue: true }, { id: 'reply', status: 'unsigned', queue: true, answer: 4 },
    { id: 'check', status: 'verification_pending' }, { id: 'A-5929-2', status: 'awaiting_answer', round: 77 },
    { id: 'changed', status: 'verification_failed' }, { id: 'signed2', status: 'signed_readonly' }
  ];
  const ctx = vm.createContext({ entries, filter: { view: 'all' }, listed: () => true, stateOf: e => e,
    inQueue: e => e.queue, fixedBlock: null, waitingRound: id => entries.find(e => e.id === id).round,
    answerOf: id => { const e = entries.find(e => e.id === id); return e.answer && { round: e.answer }; } });
  vm.runInContext(template.slice(template.indexOf('const allSections'), template.indexOf('const visibleEntries')), ctx);
  const ids = () => Array.from(vm.runInContext('queueRows()', ctx), e => e.id);
  assert.deepEqual(ids(), ['reply', 'A-5929-2', 'old', 'changed', 'check', 'sign', 'signed', 'signed2']);
  ctx.filter.view = 'queue';
  assert.deepEqual(ids(), entries.map(e => e.id));
});
