const { test } = require('node:test');
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const vm = require('node:vm');

const template = readFileSync(join(__dirname, '../../src/sayso/templates/page_template.html'), 'utf8');
const code = template.slice(template.indexOf('let savedLocal'), template.indexOf('const saveVerdicts'));

function page(api, errors) {
  const ctx = vm.createContext({ api, crypto: require('node:crypto').webcrypto, verdicts: {}, formulation: {}, refreshQueue() {}, sourceOf: () => ({}), formulationSign: () => false, entryById: {}, window: { confirm: () => true }, reportBroken: e => errors.push(e.message) });
  vm.runInContext(code + '\nsavedLocal = {}; this.save = pushVerdicts;', ctx);
  return ctx;
}

test('a refused save is visible and the pending change can be retried', async () => {
  const calls = [], errors = [];
  const ctx = page(async (method, path, changes) => {
    calls.push(JSON.parse(JSON.stringify(changes)));
    if (calls.length === 1) return { ok: false, status: 409, json: async () => ({ error: 'оценки уже изменились: A' }) };
    return { ok: true, json: async () => ({ saved: { A: { v: 'ok', at: 'today' } } }) };
  }, errors);
  ctx.verdicts.A = { v: 'ok' };
  assert.equal(await ctx.save(), false);
  assert.deepEqual(errors, ['оценки уже изменились: A']);
  assert.equal(await ctx.save(), true);
  assert.deepEqual(calls[1], calls[0]);
  assert.equal(await ctx.save(), true);
  assert.equal(calls.length, 2);
});

test('a second edit during save uses its acknowledged predecessor', async () => {
  let finish, started;
  const ready = new Promise(resolve => { started = resolve; });
  const calls = [], errors = [];
  const ctx = page(async (method, path, changes) => {
    calls.push(JSON.parse(JSON.stringify(changes)));
    if (calls.length === 1) { started(); await new Promise(resolve => { finish = resolve; }); }
    return { ok: true, json: async () => ({ saved: { A: { ...changes.A.after, at: 'today' } } }) };
  }, errors);
  ctx.verdicts.A = { v: 'ok' };
  const first = ctx.save();
  await ready;
  ctx.verdicts.A = { v: 'bad' };
  const second = ctx.save();
  finish();
  assert.equal(await first, true);
  assert.equal(await second, true);
  assert.deepEqual(calls[1], { A: { before: { v: 'ok', at: 'today' }, after: { v: 'bad' } } });
  assert.deepEqual(errors, []);
});

test('choosing the other tab preserves its rating and saves unrelated pending edits', async () => {
  const old = { v: 'bad', at: 'today' }, calls = [];
  const ctx = page(async (method, path, changes) => {
    calls.push(JSON.parse(JSON.stringify(changes)));
    if (calls.length === 1) return { status: 409, ok: false, json: async () => ({ current: { A: old } }) };
    return { ok: true, json: async () => ({ saved: { B: { v: 'ok' } } }) };
  }, []);
  ctx.window.confirm = () => false;
  ctx.verdicts.A = { v: 'ok' };
  ctx.verdicts.B = { v: 'ok' };
  assert.equal(await ctx.save(), true);
  assert.deepEqual(JSON.parse(JSON.stringify(ctx.verdicts.A)), old);
  assert.deepEqual(Object.keys(calls[1]), ['B']);
});

test('a lost acknowledgement accepts an identical recorded edit without asking twice', async () => {
  let writes = 0;
  const ctx = page(async () => {
    if (++writes === 1) throw Error('response lost');
    return { ok: false, status: 409, json: async () => ({ current: { A: { at: 'now', v: 'ok' } } }) };
  }, []);
  ctx.window.confirm = () => assert.fail('identical rating');
  ctx.verdicts.A = { v: 'ok' };
  assert.equal(await ctx.save(), false);
  assert.equal(await ctx.save(), true);
  assert.equal(writes, 2);
});
