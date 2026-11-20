const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const { chatAdopted } = require(path.join(__dirname, '../../src/sayso/templates/page_state.js'));

const chat = (at, extra = {}) => ({ v: 'ok', choice: 'ok', choiceText: 'Верно', chat: true, at, ...extra });

test('chat verdict missing on the page is adopted', () => {
  assert.deepEqual(chatAdopted({ 'S-1': { v: 'ok', choice: 'ok' } }, { 'S-1': { v: 'ok' }, 'S-2': chat('2026-11-20T10:00:00') }, new Set()), ['S-2']);
});

test('chat verdict over a demoted page verdict without a choice is adopted', () => {
  assert.deepEqual(chatAdopted({ 'S-2': { history: [{ round: 3, stale: true }] } }, { 'S-2': chat('2026-11-20T10:00:00') }, new Set()), ['S-2']);
});

test('chat verdict the page already saw is not adopted again after the owner removed it', () => {
  const seen = new Set(['S-2@2026-11-20T10:00:00']);
  assert.deepEqual(chatAdopted({}, { 'S-2': chat('2026-11-20T10:00:00') }, seen), []);
});

test('newer page verdict wins over an older chat verdict and a newer chat verdict wins over an older page one', () => {
  const local = { 'S-2': { v: 'bad', choice: 'bad', at: '2026-11-20T11:00:00' }, 'S-3': { v: 'bad', choice: 'bad', at: '2026-11-20T09:00:00' } };
  const remote = { 'S-2': chat('2026-11-20T10:00:00'), 'S-3': chat('2026-11-20T10:00:00') };
  assert.deepEqual(chatAdopted(local, remote, new Set()), ['S-3']);
});

test('page verdicts without the chat mark are never adopted', () => {
  assert.deepEqual(chatAdopted({}, { 'S-2': { v: 'ok', at: '2026-11-20T10:00:00' } }, new Set()), []);
});
