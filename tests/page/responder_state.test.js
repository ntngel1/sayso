const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const { responderState } = require(path.join(__dirname, '../../src/sayso/templates/page_state.js'));

const NOW = '2026-11-10T12:10:30Z';
const respond = fields => ({ running: true, off: false, session: 'ab76df48', failed: null, claim: null, last: 'раунд 4: продолжаю сессию', ...fields });
const rounds = [{ round: 4, request: { kind: 'question', items: [] } }, { round: 5, request: { items: [] } }];

const cases = [
  ['responder working on a question shows its round and minutes', respond({ claim: { round: 4, kind: 'batch', since: '2026-11-10T12:07:00Z' } }),
    { state: 'busy', round: 4, cls: 'c-wait busy', text: 'Ответчик разбирает вопрос 4 · 3 мин', title: 'раунд 4: продолжаю сессию' }],
  ['responder that has just taken a batch says so', respond({ claim: { round: 5, kind: 'batch', since: '2026-11-10T12:10:00Z' } }),
    { state: 'busy', text: 'Ответчик разбирает пачку 5 · только что' }],
  ['round missing from the page takes its kind from the claim', respond({ claim: { round: 6, kind: 'amendment', since: '2026-11-10T12:10:00Z' } }),
    { text: 'Ответчик разбирает поправку 6 · только что' }],
  ['busy responder adds its last action to the chip and lists recent ones in the title',
    respond({ claim: { round: 4, since: '2026-11-10T12:07:00Z' }, progress: { steps: 5, last: 'читает PartialRefundSpec.scala', recent: ['ищет refund', 'читает PartialRefundSpec.scala'] } }),
    { text: 'Ответчик разбирает вопрос 4 · 3 мин · читает PartialRefundSpec.scala', detail: 'читает PartialRefundSpec.scala',
      recent: ['ищет refund', 'читает PartialRefundSpec.scala'], steps: 5, title: 'ищет refund\nчитает PartialRefundSpec.scala' }],
  ['long last action is cut to 60 characters', respond({ claim: { round: 4, since: '2026-11-10T12:10:00Z' }, progress: { steps: 1, last: `запускает ${'x'.repeat(70)}`, recent: ['a'] } }),
    { detail: `запускает ${'x'.repeat(49)}…` }],
  ['busy responder without progress has no detail and no recent actions', respond({ claim: { round: 4, since: '2026-11-10T12:10:00Z' }, progress: null }),
    { detail: null, recent: [], steps: 0, text: 'Ответчик разбирает вопрос 4 · только что' }],
  ['responder working on an implement round says it is working', respond({ claim: { round: 7, kind: 'implement', since: '2026-11-10T12:05:00Z' } }),
    { state: 'busy', round: 7, text: 'Ответчик работает · раунд 7 · 5 мин' }],
  ['idle responder listens with its session', respond(),
    { state: 'listening', cls: 'c-wait', text: 'Ответчик слушает · сессия ab76df48' }],
  ['pack with respond false says the responder is off', respond({ off: true }),
    { state: 'off', text: 'Ответчик выключен для этого пакета', title: 'pack.yaml respond: false' }],
  ['responder busy with another pack names it and the minutes', respond({ elsewhere: { pack: 'KO-5929-spec', round: 14, kind: 'question', since: '2026-11-10T11:42:00Z' } }),
    { state: 'queued', cls: 'c-wait', text: 'Ответчик занят: KO-5929-spec, раунд 14 · 28 мин' }],
  ['own claimed round wins over another pack', respond({ claim: { round: 4, since: '2026-11-10T12:07:00Z' }, elsewhere: { pack: 'other', round: 1, since: '2026-11-10T12:00:00Z' } }),
    { state: 'busy', round: 4 }],
  ['without a live lock there is no responder', respond({ running: false, claim: { round: 4, since: '2026-11-10T12:07:00Z' } }),
    { state: 'none', cls: 'send-error', text: 'Ответчика нет', title: 'запусти sayso serve --watch --respond или sayso respond' }],
  ['failure wins over listening', respond({ failed: { round: 3, error: 'claude завершился с кодом 1' } }),
    { state: 'failed', round: 3, cls: 'send-error', text: 'Ответчик упал на раунде 3: claude завершился с кодом 1' }],
  ['failure points to the retry button', respond({ failed: { round: 3, error: 'нет ответа' } }),
    { state: 'failed', title: 'нажми «повторить» — ответчик возьмёт раунд снова' }],
];

for (const [name, given, expected] of cases) {
  test(name, () => {
    const state = responderState(given, rounds, NOW);
    assert.deepEqual(Object.fromEntries(Object.keys(expected).map(key => [key, state[key]])), expected);
  });
}

test('page without responder data shows nothing', () => {
  assert.equal(responderState(null, rounds, NOW), null);
});
