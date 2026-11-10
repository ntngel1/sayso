const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const { isNetworkError, isBug, brokenMessage, safeHtml } = require(path.join(__dirname, '../../src/sayso/templates/page_state.js'));

test('failed fetch in every browser is a network error, not a bug', () => {
  for (const message of ['Failed to fetch', 'NetworkError when attempting to fetch resource.', 'Load failed']) {
    const err = new TypeError(message);
    assert.equal(isNetworkError(err), true, message);
    assert.equal(isBug(err), false, message);
  }
});

test('type error from rendering is a bug, plain error is neither', () => {
  assert.equal(isBug(new TypeError('moved.map is not a function')), true);
  assert.equal(isBug(new ReferenceError('x is not defined')), true);
  assert.equal(isBug(new SyntaxError('Unexpected token < in JSON')), true);
  assert.equal(isBug(new Error('404')), false);
  assert.equal(isBug(null), false);
});

test('broken message names the file and line of the first stack frame', () => {
  const err = new TypeError('moved.map is not a function');
  err.stack = 'TypeError: moved.map is not a function\n    at retireHtml (http://127.0.0.1:8765/pack/page.html?x=1:1795:150)\n    at codeDetail (http://127.0.0.1:8765/pack/page.html:1830:7)';
  assert.equal(brokenMessage(err, 'карточка S-6169-20'), 'Страница сломалась: moved.map is not a function (page.html:1795) · карточка S-6169-20');
});

test('broken message takes the place of an error event and survives a thrown string', () => {
  assert.equal(brokenMessage({ message: 'boom', filename: 'http://h/pack/page.html', lineno: 12 }), 'Страница сломалась: boom (page.html:12)');
  assert.equal(brokenMessage('plain'), 'Страница сломалась: plain');
  assert.equal(brokenMessage({ message: 'boom', filename: 'http://127.0.0.1:8765/p/ko-6169/', lineno: 3 }), 'Страница сломалась: boom (page.html:3)');
});

test('failing render gives a stub with the id and message and reports the error', () => {
  const reported = [];
  const html = safeHtml('S-6169-20', () => { throw new TypeError('moved.map is not a function'); }, (err, where) => reported.push([err.message, where]));
  assert.equal(html, '<section class="p-card broken" data-broken="S-6169-20">Карточка S-6169-20 не отрисовалась: moved.map is not a function</section>');
  assert.deepEqual(reported, [['moved.map is not a function', 'карточка S-6169-20']]);
});

test('successful render passes through untouched', () => {
  assert.equal(safeHtml('S-1', () => '<p>ok</p>', () => assert.fail('no report')), '<p>ok</p>');
});
