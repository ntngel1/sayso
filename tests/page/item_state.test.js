const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const { itemState, unsentIn, followupOf } = require(path.join(__dirname, '../../src/sayso/templates/page_state.js'));

const scenario = (claim = {}, extra = {}) => ({ id: 'S-1-1', kind: 'claim', claim: { mode: 'draft', queue: true, ...claim }, ...extra });
const decision = (fields = {}, extra = {}) => ({ id: 'D-1-1', kind: 'decision', decision: { mode: 'draft', queue: true, options: [{ id: 'a' }, { id: 'b' }], ...fields }, ...extra });
const draftScenario = claim => ({ id: 'S-1-3', kind: 'claim', claim: { mode: 'draft', requires: { decision: 'D-1-1', option: 'a' }, exclusive_with: [], ...claim } });
const round = (n, items, response) => ({ round: n, request: { items }, ...(response ? { response: { items: response } } : {}) });

const cases = [
  ['no verdict in the queue is unsigned', scenario(), null, [], {}, { status: 'unsigned', queue: true }],
  ['open fork without choice waits for a choice', decision(), null, [], {}, { status: 'unsigned', reason: 'ждёт выбора' }],
  ['optional test is unsigned but out of the queue', scenario({ queue: false, mode: 'pin' }), null, [], {}, { status: 'unsigned', queue: false }],
  ['grouped scenario is out of the queue', scenario(), null, [], { grouped: true }, { status: 'unsigned', queue: false }],
  ['confirmation not sent yet is unsent', scenario(), { v: 'ok', choice: 'ok' }, [], {}, { status: 'unsent', queue: false }],
  ['note without send is unsent', scenario(), { v: 'bad', choice: 'bad', note: 'не так' }, [], {}, { status: 'unsent' }],
  ['ask without a note is unsent too', scenario(), { v: 'ask', choice: 'ask', note: '' }, [], {}, { status: 'unsent' }],
  ['choice of a fork not sent is unsent', decision(), { v: 'bad', choice: 'opt1' }, [], {}, { status: 'unsent' }],
  ['sent confirmation is sent', scenario(), { v: 'ok', choice: 'ok', sent: 2 }, [], {}, { status: 'sent', queue: false }],
  ['note in a round without response awaits an answer', scenario(), { v: 'bad', sent: 3 }, [round(3, [{ id: 'S-1-1', verdict: 'bad' }])], {},
    { status: 'awaiting_answer', reason: 'пачка 3 у агента' }],
  ['asked question awaits an answer', scenario(), { v: 'ask', note: 'почему?', sent: 4 }, [round(4, [{ id: 'S-1-1', verdict: 'ask' }])], {},
    { status: 'awaiting_answer', reason: 'вопрос задан' }],
  ['answer without reply is answered and queued', scenario({ queue: false, mode: 'review' }), { v: 'bad', sent: 3 },
    [round(3, [{ id: 'S-1-1', verdict: 'bad' }], [{ id: 'S-1-1', status: 'fixed', text: 'ok' }])], {}, { status: 'answered', queue: true }],
  ['fixed answer on a fork is a notice and keeps the choice sent', decision(), { v: 'bad', choice: 'opt1', sent: 3 },
    [round(3, [{ id: 'D-1-1', verdict: 'bad' }], [{ id: 'D-1-1', status: 'fixed', text: 'Выбор принят' }])], {}, { status: 'sent', reason: '✓', queue: false }],
  ['plain answer on a fork is a notice too', decision(), { v: 'ok', choice: 'opt0', sent: 3 },
    [round(3, [{ id: 'D-1-1', verdict: 'ok' }], [{ id: 'D-1-1', status: 'answered' }])], {}, { status: 'sent', queue: false }],
  ['needs-owner answer on a fork is answered', decision(), { v: 'bad', choice: 'opt1', sent: 3 },
    [round(3, [{ id: 'D-1-1', verdict: 'bad' }], [{ id: 'D-1-1', status: 'needs-owner' }])], {}, { status: 'answered', queue: true }],
  ['fixed answer on a draft scenario returns it to the queue for a new verdict', scenario({ queue: false }), { v: 'bad', note: 'не так', sent: 3 },
    [round(3, [{ id: 'S-1-1', verdict: 'bad' }], [{ id: 'S-1-1', status: 'fixed' }])], {}, { status: 'unsigned', reason: 'ответ получен — оцени заново', queue: true }],
  ['disagree answer on a draft assumption returns it to the queue too', { id: 'A-1-1', kind: 'assumption', assumption: { mode: 'draft' } }, { v: 'bad', sent: 3 },
    [round(3, [{ id: 'A-1-1', verdict: 'bad' }], [{ id: 'A-1-1', status: 'disagree' }])], {}, { status: 'unsigned', reason: 'ответ получен — оцени заново', queue: true }],
  ['old accepted reply on a draft scenario without history asks for a new verdict', scenario(), { v: 'bad', sent: 6, reply: { round: 6, v: 'accept' } },
    [round(6, [{ id: 'S-1-1', verdict: 'bad' }], [{ id: 'S-1-1', status: 'fixed' }])], {}, { status: 'unsigned', reason: 'ответ получен — оцени заново', queue: true }],
  ['verdict after an answer on a draft scenario is a plain unsent verdict', scenario(),
    { v: 'ok', choice: 'ok', history: [{ round: 6, v: 'bad', sent: 6, reply: { round: 6, v: 'accept' } }] },
    [round(6, [{ id: 'S-1-1', verdict: 'bad' }], [{ id: 'S-1-1', status: 'fixed' }])], {}, { status: 'unsent', queue: false }],
  ['sent verdict after an answer on a draft scenario is sent', scenario(), { v: 'ok', choice: 'ok', sent: 7, history: [{ round: 6, v: 'bad', sent: 6 }] },
    [round(6, [{ id: 'S-1-1', verdict: 'bad' }], [{ id: 'S-1-1', status: 'fixed' }])], {}, { status: 'sent', queue: false }],
  ['answer to a question returns a scenario to the choice', scenario({ queue: false }), { v: 'ask', choice: 'ask', note: 'почему?', sent: 4 },
    [round(4, [{ id: 'S-1-1', verdict: 'ask' }], [{ id: 'S-1-1', status: 'answered', text: 'потому что' }])], {},
    { status: 'unsigned', reason: 'ответ получен — реши', queue: true }],
  ['needs-owner answer to a question on a fork returns it to the choice', decision(), { v: 'ask', choice: 'ask', note: 'почему?', sent: 4 },
    [{ ...round(4, [{ id: 'D-1-1', verdict: 'ask' }], [{ id: 'D-1-1', status: 'needs-owner' }]), request: { kind: 'question', items: [{ id: 'D-1-1', verdict: 'ask' }] } }], {},
    { status: 'unsigned', reason: 'ответ получен — реши', queue: true }],
  ['plain answer to a question on a fork is not a notice', decision(), { v: 'ask', choice: 'ask', note: 'почему?', sent: 4 },
    [round(4, [{ id: 'D-1-1', verdict: 'ask' }], [{ id: 'D-1-1', status: 'answered' }])], {}, { status: 'unsigned', queue: true }],
  ['choice after an answered question is a plain unsent verdict', scenario(), { v: 'ok', choice: 'ok', history: [{ round: 4, v: 'ask', note: 'почему?', sent: 4 }] },
    [round(4, [{ id: 'S-1-1', verdict: 'ask' }], [{ id: 'S-1-1', status: 'answered' }])], {}, { status: 'unsent', queue: false }],
  ['sent choice after an answered question is sent', scenario(), { v: 'ok', choice: 'ok', sent: 5, history: [{ round: 4, v: 'ask', note: 'почему?', sent: 4 }] },
    [round(4, [{ id: 'S-1-1', verdict: 'ask' }], [{ id: 'S-1-1', status: 'answered' }])], {}, { status: 'sent' }],
  ['accepted answer on a fork is done', decision(), { v: 'bad', choice: 'opt1', sent: 3, reply: { round: 3, v: 'accept' } },
    [round(3, [{ id: 'D-1-1', verdict: 'bad' }], [{ id: 'D-1-1', status: 'fixed' }])], {}, { status: 'sent' }],
  ['accepted answer on a pin asks for a new signature', scenario({ mode: 'pin' }), { v: 'bad', sent: 3, reply: { round: 3, v: 'accept' } },
    [round(3, [{ id: 'S-1-1', verdict: 'bad' }], [{ id: 'S-1-1', status: 'fixed' }])], {},
    { status: 'unsigned', reason: 'ответ принят — подпиши обновлённый текст', resign: true, queue: true }],
  ['rejected answer not sent yet is unsent', decision(), { v: 'bad', choice: 'opt1', sent: 3, reply: { round: 3, v: 'reject', note: 'нет' } },
    [round(3, [{ id: 'D-1-1', verdict: 'bad' }], [{ id: 'D-1-1', status: 'answered' }])], {}, { status: 'unsent' }],
  ['rechoice after an answer drops the old answer', decision(), { v: 'ok', choice: 'opt0', history: [{ round: 3, v: 'bad' }] },
    [round(3, [{ id: 'D-1-1', verdict: 'bad' }], [{ id: 'D-1-1', status: 'answered' }])], {}, { status: 'unsent' }],
  ['verdict demoted after a text change is stale', scenario(), { history: [{ round: 1, v: 'ok', stale: true }] }, [], {}, { status: 'stale', queue: true }],
  ['changed text after an accepted answer is stale and queued', scenario({ stale: 'было', section: 'resign', queue_state: 'stale' }),
    { history: [{ round: 14, v: 'bad', sent: 14, reply: { round: 14, v: 'accept' } }, { round: 0, v: 'ok', stale: true }], reply: { round: 14, v: 'accept' } },
    [round(14, [{ id: 'S-1-1', verdict: 'bad' }], [{ id: 'S-1-1', status: 'needs-owner' }])], {}, { status: 'stale', queue: true }],
  ['changed signed text without verdict is stale', scenario({ stale: 'было', section: 'resign', resign_at: '2026-11-04T11:11' }), null, [], {},
    { status: 'stale', reason: 'текст изменён после подписи 04.11' }],
  ['stale queue state is stale', scenario({ queue_state: 'stale' }), null, [], {}, { status: 'stale', queue: true }],
  ['queued state keeps an item out of the queue when the pack does', scenario({ queue: false, queue_state: 'queued' }), null, [], {}, { status: 'unsigned', queue: false }],
  ['signed item is read-only', scenario({ signed: '04.11' }, { readonly: true }), { v: 'ok', sent: 1 }, [], {}, { status: 'signed_readonly', queue: false }],
  ['retiring scenario signed before asks to confirm the retirement', scenario({ stale: 'было', section: 'retire', retired: { by: 'D-1-1' } }), null, [], {},
    { status: 'unsigned', reason: 'снимается — подтверди', queue: true }],
  ['confirmed retirement is an ordinary unsent verdict', scenario({ section: 'retire', retired: { by: 'D-1-1' } }), { v: 'ok', choice: 'retire' }, [], {},
    { status: 'unsent', queue: false }],
  ['signed retirement is read-only and says retired', scenario({ section: 'retired', queue: false, retired: { by: 'D-1-1' } }, { readonly: true }), null, [], {},
    { status: 'signed_readonly', reason: 'снят', queue: false }],
  ['signed item reopened for a product rechoice is editable', decision({}, { readonly: true }), null, [], { rechoosing: true }, { status: 'unsigned' }],
  ['scenario waiting for a decision is out of the queue', scenario({ queue_state: 'waits_decision', queue_reason: 'ждёт D-56', requires: { decision: 'D-1-56', option: 'b' } }),
    null, [], {}, { status: 'waits_decision', reason: 'ждёт D-56', queue: false }],
  ['dropped scenario is out of the queue', scenario({ queue_state: 'dropped', queue_reason: 'выбран a' }), null, [], {}, { status: 'dropped', reason: 'выбран a', queue: false }],
  ['choosing the required option queues a waiting scenario', scenario({ queue_state: 'waits_decision', requires: { decision: 'D-1-56', option: 'b' } }), null, [],
    { chosen: 'b' }, { status: 'unsigned', queue: true }],
  ['choosing another option drops a waiting scenario', scenario({ queue_state: 'waits_decision', requires: { decision: 'D-1-56', option: 'b' } }), null, [],
    { chosen: 'a' }, { status: 'dropped', reason: 'выбран другой вариант D-56', queue: false }],
  ['draft scenario of an unchosen fork waits for it', draftScenario({ queue_state: 'waits_decision', queue_reason: 'ждёт D-1-1' }), null, [], {},
    { status: 'waits_decision', reason: 'ждёт D-1-1' }],
  ['draft scenario opens when its option is chosen before sending', draftScenario({ queue_state: 'waits_decision', queue_reason: 'ждёт D-1-1' }), null, [],
    { chosen: 'a' }, { status: 'unsigned' }],
  ['draft scenario drops when another option is chosen before sending', draftScenario({ queue_state: 'waits_decision', queue_reason: 'ждёт D-1-1' }), null, [],
    { chosen: 'b' }, { status: 'dropped', reason: 'выбран другой вариант D-1' }],
  ['draft scenario dropped by a signed option stays dropped without a new choice', draftScenario({ queue_state: 'dropped', queue_reason: 'выпал: D-1-1 = b' }), null, [], {},
    { status: 'dropped', reason: 'выпал: D-1-1 = b' }],
  ['draft scenario without requires keeps its verdict', draftScenario({ requires: null }), { v: 'ok', choice: 'ok' }, [], {}, { status: 'unsent' }],
  ['locked test waits for forks', scenario({ mode: 'pin', locked: true, pin_reason: { kind: 'first' } }), null, [], {},
    { status: 'waits_decision', reason: 'заблок.', detail: 'заблок. · первый раз' }],
  ['group verdict on a scenario that left the group asks for a signature', scenario(), { v: 'ok', choice: 'group' }, [], {},
    { status: 'unsigned', reason: 'групповая подпись снята' }]
];

for (const [name, item, verdict, rounds, context, expected] of cases) {
  test(name, () => {
    const state = itemState(item, verdict, rounds, context);
    assert.deepEqual(Object.fromEntries(Object.keys(expected).map(key => [key, state[key]])), expected);
  });
}

test('send counter counts every unsent verdict whatever its kind', () => {
  const verdicts = [
    [scenario(), { v: 'ok', choice: 'ok' }],
    [scenario(), { v: 'ok', choice: 'ok', via: 'rule' }],
    [decision(), { v: 'bad', choice: 'opt1' }],
    [scenario(), { v: 'bad', choice: 'bad', note: 'не так' }],
    [scenario(), { v: 'ask', choice: 'ask', note: '' }],
    [scenario(), { v: 'ok', choice: 'ok', sent: 2 }],
    [scenario({}, { readonly: true }), { v: 'ok' }],
    [scenario(), null]
  ];
  assert.equal(unsentIn(verdicts.map(([item, verdict]) => itemState(item, verdict, []))), 5);
});

test('repeated error after an answer on a draft scenario follows up the answer round', () => {
  assert.deepEqual(followupOf(scenario(), { v: 'bad', note: 'всё ещё не так', history: [{ round: 6, v: 'bad', sent: 6 }] }), { followup_of: 6 });
});

test('verdict without an answer before it or on a fork is not a follow-up', () => {
  assert.deepEqual(followupOf(scenario(), { v: 'bad', note: 'не так' }), {});
  assert.deepEqual(followupOf(scenario(), { v: 'bad', history: [{ round: 0, v: 'ok', choice: 'group' }] }), {});
  assert.deepEqual(followupOf(decision(), { v: 'bad', choice: 'opt1', history: [{ round: 3, v: 'ok' }] }), {});
});
