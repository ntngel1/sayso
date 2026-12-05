const { test } = require('node:test');
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const vm = require('node:vm');

const template = readFileSync(join(__dirname, '../../src/sayso/templates/page_template.html'), 'utf8');
const code = template.slice(template.indexOf('let savedLocal'), template.indexOf('const saveVerdicts'));

function page(api, errors) {
  const ctx = vm.createContext({ api, verdicts: {}, formulation: {}, reportBroken: e => errors.push(e.message) });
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
