const test = require('node:test');
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const vm = require('node:vm');

const template = readFileSync(join(__dirname, '../../src/sayso/templates/page_template.html'), 'utf8');
const route = template.slice(template.indexOf('  const link = new URLSearchParams'), template.indexOf('  every(async () => { if (server.rounds'));

function navigate(search, state) {
  const events = [];
  vm.runInNewContext(route, {
    URLSearchParams, window: { location: { search } }, carry: { state }, kept: !!state, DATA: { task: true }, setView: view => events.push(view),
    entryById: { 'pin:S-1': {} }, openEntry: id => events.push(id), refreshQueue() {},
    restoreView: () => events.push('restore'), scrollCurrentIntoView() {}, alertBar: message => events.push(message)
  });
  return events;
}

test('a direct link opens the requested item and preserves subsequent navigation on data refresh', () => {
  assert.deepEqual(navigate('?item=pin%3AS-1'), ['pin:S-1']);
  assert.deepEqual(navigate('?item=pin%3AS-1', { currentId: 'other' }), ['restore']);
  assert.deepEqual(navigate('?item=missing'), ['Карточки missing больше нет в этом пакете']);
  assert.deepEqual(navigate('?view=tests'), ['tests']);
});
