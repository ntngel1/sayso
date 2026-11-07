const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const { wordDiff } = require(path.join(__dirname, '../../src/sayso/templates/page_state.js'));

test('equal texts are one unchanged run', () => {
  assert.deepEqual(wordDiff('ответ 200 без тела', 'ответ 200 без тела'), [['=', 'ответ 200 без тела']]);
});

test('replaced word is deleted then inserted between unchanged runs', () => {
  assert.deepEqual(wordDiff('ответ 403 сразу', 'ответ 401 сразу'), [['=', 'ответ '], ['-', '403'], ['+', '401'], ['=', ' сразу']]);
});

test('inserted word comes with its space', () => {
  assert.deepEqual(wordDiff('ответ сразу', 'ответ 401 сразу'), [['=', 'ответ '], ['+', '401 '], ['=', 'сразу']]);
});
