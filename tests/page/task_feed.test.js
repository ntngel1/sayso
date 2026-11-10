const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const { taskFeed } = require(path.join(__dirname, '../../src/sayso/templates/page_state.js'));

test('work rounds and discussions merge into one feed, newest first', () => {
  const feed = taskFeed([
    { id: 'раунд 3', at: '2026-11-10T09:00:12+00:00' },
    { id: 'раунд 1', at: '2026-11-09T18:30:00+00:00' },
    { id: 'task:2', at: '2026-11-10T10:15' },
    { id: 'task:1', at: '2026-11-10T08:40' }]);
  assert.deepEqual(feed.map(x => x.id), ['task:2', 'раунд 3', 'task:1', 'раунд 1']);
});

test('on equal time a running work round goes above, the rest keep their order', () => {
  const feed = taskFeed([
    { id: 'раунд 2', at: '2026-11-10T10:15', live: false },
    { id: 'task:1', at: '2026-11-10T10:15' },
    { id: 'раунд 4', at: '2026-11-10T10:15', live: true },
    { id: 'task:3', at: '' }]);
  assert.deepEqual(feed.map(x => x.id), ['раунд 4', 'раунд 2', 'task:1', 'task:3']);
});

test('empty feed stays empty', () => {
  assert.deepEqual(taskFeed([]), []);
});
