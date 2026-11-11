const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const { taskFeed, taskFollowup } = require(path.join(__dirname, '../../src/sayso/templates/page_state.js'));

test('work rounds and questions merge into one feed, oldest first', () => {
  const feed = taskFeed([
    { id: 'раунд 3', at: '2026-11-10T09:00:12+00:00' },
    { id: 'раунд 1', at: '2026-11-09T18:30:00+00:00' },
    { id: 'task:2', at: '2026-11-10T10:15' },
    { id: 'task:1', at: '2026-11-10T08:40' }]);
  assert.deepEqual(feed.map(x => x.id), ['раунд 1', 'task:1', 'раунд 3', 'task:2']);
});

test('on equal time a running work round goes below, the rest keep their order', () => {
  const feed = taskFeed([
    { id: 'раунд 4', at: '2026-11-10T10:15', live: true },
    { id: 'раунд 2', at: '2026-11-10T10:15', live: false },
    { id: 'task:1', at: '2026-11-10T10:15' },
    { id: 'task:3', at: '' }]);
  assert.deepEqual(feed.map(x => x.id), ['task:3', 'раунд 2', 'task:1', 'раунд 4']);
});

test('empty feed stays empty', () => {
  assert.deepEqual(taskFeed([]), []);
});

const answered = (round, id) => ({ round, request: { items: [{ id }] }, response: { items: [{ id, status: 'answered', text: 'да' }] } });

test('a new question follows up the last answered one, skipping a question still waiting', () => {
  const verdicts = { 'task:1': { v: 'ask', sent: 4 }, 'task:2': { v: 'ask', sent: 6 }, 'task:3': { v: 'ask', sent: 7 } };
  const rounds = [answered(4, 'task:1'), answered(6, 'task:2'), { round: 7, request: { items: [{ id: 'task:3' }] } }];
  assert.deepEqual(taskFollowup(['task:1', 'task:2', 'task:3'], verdicts, rounds), { key: 'task:2', round: 6 });
});

test('without answered questions a new question has no follow-up', () => {
  const verdicts = { 'task:1': { v: 'ask' }, 'task:2': { v: 'ask', sent: 3 } };
  assert.equal(taskFollowup(['task:1', 'task:2'], verdicts, [{ round: 3, request: { items: [{ id: 'task:2' }] } }]), null);
});
