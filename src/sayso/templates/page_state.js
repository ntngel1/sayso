const OPEN_STATUSES = ['unsigned', 'stale', 'answered'];
const stateDayMonth = date => date ? date.slice(8, 10) + '.' + date.slice(5, 7) : '';
const stateShortId = id => String(id || '').replace(/^(?:pin:)?((?:verify:)?[SDA])-\d+-/, '$1-');

function roundsWith(id, rounds) {
  return (rounds || []).filter(r => r.request.items.some(i => i.id === id));
}

function answerIn(id, verdict, rounds) {
  const latest = roundsWith(id, rounds).at(-1);
  const answer = latest?.response?.items?.find(i => i.id === id);
  const question = latest?.request.kind === 'question' || latest?.request.items.find(i => i.id === id)?.verdict === 'ask';
  return answer && latest.round > (verdict?.history?.at(-1)?.round ?? 0) ? { round: latest.round, ...answer, question } : null;
}

function waitingIn(id, rounds) {
  const latest = roundsWith(id, rounds).at(-1);
  return latest && !latest.response ? latest.round : null;
}

const replyIn = (answer, verdict) => answer && verdict?.reply?.round === answer.round ? verdict.reply : null;
const NOTICE_STATUSES = ['fixed', 'answered'];
const draftItem = item => !!item && item.kind !== 'decision' && (item.mode || (item.claim || item.assumption || {}).mode) === 'draft';
const isNotice = (item, answer) => !!answer && (draftItem(item) || item?.kind === 'decision' && NOTICE_STATUSES.includes(answer.status));
const followupOf = (item, verdict) => {
  const last = verdict?.history?.at(-1);
  return draftItem(item) && last?.round && !last.stale ? { followup_of: last.round } : {};
};

const PIN_REASON = reason => reason.kind === 'rejected' ? 'прежняя подпись: не про это'
  : reason.kind === 'changed' ? `тесты изменились после подписи ${stateDayMonth(reason.at)}` : 'первый раз';

const JUDGE_WORDS = { protects: 'защищает', does_not_protect: 'не защищает', unsure: 'не уверен', stale: 'устарел' };
const MUTATION_WORDS = { killed: 'поймана', survived: 'выжила', pending: 'описана, не прогонялась', none: 'в журнале нет' };
const pendingMutationHint = (proof, risk) => proof?.mutation === 'pending' && risk === 'high' && !proof.enough
  ? 'Мутацию описали, но ещё не запускали. Попроси агента прогнать её (sayso mutations-plan → sayso mutations) и пересобрать пакет с --mutations — или подпиши сам, прочитав тест.'
  : '';

const RISK_CHOICE = 'risk';
const VERIFY_CHOICE = 'verify';
const verificationOutcome = source => source.verification_outcome || source.status || 'unverified';
const checkableAssumption = item => !!item.assumption && (item.mode || item.assumption.mode) === 'draft'
  && !item.assumption.retired && verificationOutcome(item.assumption) === 'unverified';
const verificationState = status => status === 'verification_pending' || status === 'verification_failed';
const formulationSign = (source, verdict) => source?.section === 'unverified' && verdict?.v === 'ok' && ![RISK_CHOICE, VERIFY_CHOICE].includes(verdict.choice);

function unsignedReason(item, source) {
  const proof = source.evidence_of;
  if (proof && !proof.enough) return proof.found === false ? 'тест не найден' : !proof.red ? 'нет красного прогона' : proof.mutation === 'survived' ? 'мутация выжила'
    : proof.mutation === 'pending' ? 'мутация не прогонялась' : proof.judge ? `судья: ${JUDGE_WORDS[proof.judge] || proof.judge}` : 'нет мутации';
  if (source.pin_reason) return PIN_REASON(source.pin_reason);
  if (item.kind === 'decision' && item.decision?.options) return 'ждёт выбора';
  if (source.section === 'unverified') return `не проверено: ${source.unverified}`;
  return '';
}

function branchOf(source, chosen) {
  if (!source.requires || chosen === undefined || chosen === null) return null;
  return chosen === source.requires.option ? 'queued' : 'dropped';
}

function rewrittenBy(entry, optionId) {
  const decision = entry?.decision || {};
  const option = (decision.options || []).find(o => o.id === optionId);
  if (!option) return [];
  if (option.rewrites) return option.rewrites;
  return option.mark === 'реализовано' || decision.implemented === optionId ? [] : decision.claims || [];
}

function choicePending(verdict, rounds) {
  if (!verdict?.sent) return true;
  return !(rounds || []).find(r => r.round === verdict.sent)?.response;
}

function itemState(item, verdict, rounds, context = {}) {
  const source = item.claim || item.decision || item.assumption || {};
  const requesting = verdict?.choice === VERIFY_CHOICE;
  const v = requesting ? {} : verdict || {};
  const branch = branchOf(source, context.chosen);
  const queueState = branch || source.queue_state;
  const queued = !context.grouped && (branch === 'queued' || !!source.queue);
  const answer = answerIn(item.id, v, rounds);
  const result = (status, reason, extra = {}) => ({ status, reason, queue: OPEN_STATUSES.includes(status) && (queued || !!answer), ...extra });
  if (queueState === 'dropped') return result('dropped', branch ? `выбран другой вариант ${stateShortId(source.requires.decision)}` : source.queue_reason || 'вне выбранной ветви');
  if (queueState === 'waits_decision') return result('waits_decision', source.queue_reason || `ждёт ${stateShortId(source.requires?.decision)}`);
  if (context.held) return result('held', `меняется выбором ${context.held.option} в ${stateShortId(context.held.decision)}, подпись придержана`, { decision: context.held.decision });
  if (source.locked) return result('waits_decision', 'заблок.', { detail: source.pin_reason ? `заблок. · ${PIN_REASON(source.pin_reason)}` : '' });
  if (item.assumption && !source.retired && verificationOutcome(source) === 'contradicted')
    return result('verification_failed', 'Опровергнуто · нужна доработка');
  if (requesting && verdict.v === 'ok' && checkableAssumption(item)
      && verdict.hash && verdict.hash === (source.verdict_hash || source.hash)) {
    const plan = source.verification_plan || {};
    return result('verification_pending', plan.blocked_by || (plan.environment ? `Ждёт проверки · ${plan.environment}` : 'Требует проверки'));
  }
  if (item.readonly && !context.rechoosing) return result('signed_readonly', source.docs ? 'документ' : source.section === 'retired' ? 'снят' : '✓', { detail: source.signed || '' });
  if (!v.v && source.retired) return result('unsigned', 'снимается — подтверди');
  if (!v.v && (v.history?.at(-1)?.stale || source.stale || source.section === 'resign' || source.queue_state === 'stale'))
    return result('stale', source.resign_at ? `текст изменён после подписи ${stateDayMonth(source.resign_at)}` : 'изменён',
      source.pin_reason ? { detail: PIN_REASON(source.pin_reason) } : {});
  const reply = replyIn(answer, v), waiting = waitingIn(item.id, rounds);
  const mode = item.mode || source.mode;
  if (answer && draftItem(item)) return result('unsigned', answer.question ? 'ответ получен — реши' : 'ответ получен — оцени заново');
  if (answer && !reply && !answer.question && !isNotice(item, answer)) return result('answered', 'ответ');
  if (answer?.question && !reply && v.v === 'ask') return result('unsigned', 'ответ получен — реши');
  if (mode === 'pin' && item.kind !== 'decision' && ['ask', 'bad'].includes(v.v) && reply?.v === 'accept')
    return result('unsigned', 'ответ принят — подпиши обновлённый текст', { resign: true });
  if (mode === 'draft' && v.choice === 'group' && !item.guard && !source.group) return result('unsigned', 'групповая подпись снята', { resign: true });
  if (reply) return reply.v === 'reject' && !reply.sent ? result('unsent', 'не так — уйдёт в пачку') : result('sent', '✓');
  if (waiting) return result('awaiting_answer', v.v === 'ask' ? 'вопрос задан' : `пачка ${waiting} у агента`);
  if (!v.v) return result('unsigned', unsignedReason(item, source), source.pin_reason ? { detail: PIN_REASON(source.pin_reason) } : {});
  return v.sent ? result('sent', '✓') : result('unsent', '✓ · не отправлено');
}

const SCOPE_PREFIX = 'scope:';
function scopeState(entry, verdict, rounds, amendments) {
  const id = SCOPE_PREFIX + entry.index, latest = roundsWith(id, rounds).at(-1);
  const answer = latest?.response?.items?.find(i => i.id === id);
  const asked = latest?.request.items.find(i => i.id === id);
  const result = (status, reason, canSend) => ({ status, reason, canSend, round: latest?.round ?? null, what: asked?.what || verdict?.what || '',
    answer: answer ? { round: latest.round, ...answer } : null });
  if (entry.amendment) {
    const amendment = (amendments || []).find(a => a.id === entry.amendment);
    return result('amended', `снято поправкой ${entry.amendment}${amendment?.round ? ` (раунд ${amendment.round})` : ''}`, false);
  }
  if (latest && !latest.response) return result('sent', `отправлено агенту, раунд ${latest.round}`, false);
  if (verdict?.ask_now) return result('sending', 'отправляется…', false);
  if (answer?.status === 'fixed') return result('answered', `агент вписал поправку, раунд ${latest.round} — пакет ещё не пересобран`, false);
  if (answer) return result('answered', `ответ агента, раунд ${latest.round}`, true);
  return result('in_scope', 'в рамке', true);
}
const scopeLeft = scope => (scope?.non_goals || []).filter(entry => !entry.amendment).length;
const scopeLifted = scope => (scope?.non_goals || []).filter(entry => entry.amendment).length;

function wordDiff(a, b) {
  const x = String(a).split(/(\s+)/).filter(Boolean), y = String(b).split(/(\s+)/).filter(Boolean);
  const common = Array.from({ length: x.length + 1 }, () => new Array(y.length + 1).fill(0));
  for (let i = x.length - 1; i >= 0; i--) for (let j = y.length - 1; j >= 0; j--)
    common[i][j] = x[i] === y[j] ? common[i + 1][j + 1] + 1 : Math.max(common[i + 1][j], common[i][j + 1]);
  const ops = [];
  const push = (kind, token) => { const last = ops.at(-1); if (last?.[0] === kind) last[1] += token; else ops.push([kind, token]); };
  let i = 0, j = 0;
  while (i < x.length || j < y.length) {
    if (i < x.length && j < y.length && x[i] === y[j]) { push('=', x[i++]); j++; }
    else if (i < x.length && (j === y.length || common[i + 1][j] >= common[i][j + 1])) push('-', x[i++]);
    else push('+', y[j++]);
  }
  return ops;
}

const ROUND_WORDS = { batch: 'пачку', question: 'вопрос', amendment: 'поправку' };
const sinceText = (since, nowIso) => {
  const minutes = Math.floor((Date.parse(nowIso) - Date.parse(since)) / 60000);
  return minutes >= 1 ? `${minutes} мин` : 'только что';
};
const chatPhrase = inputs => `Пришла пачка по пакету ${inputs || ''} — разбери по скиллу review-pack`;
function responderState(respond, rounds, nowIso) {
  if (!respond) return null;
  const { claim, failed, taken, listener } = respond;
  const kindOf = c => (rounds || []).find(r => r.round === c.round)?.request?.kind || c.kind || 'batch';
  if (respond.running && claim) {
    const kind = kindOf(claim);
    const { steps = 0, last = null, recent = [] } = respond.progress || {};
    const detail = last && last.length > 60 ? `${last.slice(0, 59)}…` : last;
    const what = kind === 'implement' ? `Ответчик работает · раунд ${claim.round}` : `Ответчик разбирает ${ROUND_WORDS[kind] || 'раунд'} ${claim.round}`;
    return { state: 'busy', round: claim.round, cls: 'c-wait busy', title: recent.length ? recent.join('\n') : respond.last || '',
      detail, recent, steps,
      text: `${what} · ${sinceText(claim.since, nowIso)}${detail ? ` · ${detail}` : ''}` };
  }
  if (taken) {
    const kind = kindOf(taken);
    const what = kind === 'implement' ? `Агент в сессии работает · раунд ${taken.round}` : `Агент в сессии разбирает ${ROUND_WORDS[kind] || 'раунд'} ${taken.round}`;
    return { state: 'session', round: taken.round, cls: 'c-wait busy', title: `взял ${taken.by || 'сессия'}`, detail: null, recent: [], steps: 0,
      text: `${what} · ${sinceText(taken.since, nowIso)}` };
  }
  if (listener) return { state: 'waiting', cls: 'c-wait', text: 'Сессия агента ждёт твоих подписей',
    title: `ждёт ${listener.by || 'сессия'} с ${String(listener.since || '').slice(0, 16).replace('T', ' ')}` };
  if (respond.running && failed) return { state: 'failed', round: failed.round, cls: 'send-error', text: `Ответчик упал на раунде ${failed.round}: ${failed.error || ''}`,
    title: 'нажми «повторить» — ответчик возьмёт раунд снова' };
  if (respond.running && respond.off) return { state: 'off', cls: 'c-wait', text: 'Ответчик выключен для этого пакета', title: 'pack.yaml respond: false' };
  if (respond.running && respond.elsewhere) {
    const { pack, round, since } = respond.elsewhere;
    return { state: 'queued', cls: 'c-wait', title: 'ответчик на машине один: раунды этого пакета он возьмёт следующими',
      text: `Ответчик занят: ${pack}, раунд ${round} · ${sinceText(since, nowIso)}` };
  }
  if (!respond.running) return { state: 'none', cls: 'c-wait idle', phrase: chatPhrase(respond.inputs),
    text: 'Агент не слушает: открой сессию Codex или Claude Code в репозитории и скажи «продолжай»',
    title: 'запасной вариант — фоновый ответчик: sayso serve --watch --respond' };
  return { state: 'listening', cls: 'c-wait', text: `Ответчик слушает${respond.session ? ` · сессия ${respond.session}` : ''}`, title: respond.last || '' };
}

// с живой сессией общий вопрос по задаче — это чат; лента нужна фоновому ответчику и уже начатым разговорам
const taskScreenShown = (respond, history) => history > 0 || !!respond?.running;

function deniedChips(denied) {
  return (denied || []).map(({ rule, command, round }) => {
    const cut = command.length > 60 ? `${command.slice(0, 59)}…` : command;
    return { rule, title: command, text: `Ответчику отказано: ${cut} (раунд ${round})`, button: `разрешить ${rule}` };
  });
}

function implementState(rounds, unsent) {
  const open = (rounds || []).find(r => !r.response);
  if (open?.request.kind === 'implement') return { enabled: false, running: true, reason: `Работа идёт · раунд ${open.round}`, round: open.round };
  const chained = (rounds || []).find(r => !r.response && r.request.then_implement);
  if (chained) return { enabled: false, running: false, queued: true, reason: `Работа начнётся после раунда ${chained.round}`, round: chained.round };
  if (open) return { enabled: false, running: false, reason: `Идёт раунд ${open.round}`, round: open.round };
  if (unsent) return { enabled: false, running: false, reason: `Сначала отправь оценки: ${unsent}`, round: null };
  return { enabled: true, running: false, reason: '', round: null };
}

const NETWORK_WORDS = /fetch|network|load failed/i;
const BUG_NAMES = ['TypeError', 'ReferenceError', 'RangeError', 'SyntaxError'];
const isNetworkError = err => err?.name === 'NetworkError' || (err?.name === 'TypeError' && NETWORK_WORDS.test(err.message || ''));
const isBug = err => BUG_NAMES.includes(err?.name) && !isNetworkError(err);
const fileOf = url => String(url).split(/[?#]/)[0].split('/').pop() || 'page.html';
function brokenPlace(err) {
  if (err?.filename) return `${fileOf(err.filename)}:${err.lineno}`;
  const frame = /(?:\(|@|at )((?:https?|file):[^\s()]+?):(\d+):\d+/.exec(String(err?.stack || ''));
  return frame ? `${fileOf(frame[1])}:${frame[2]}` : '';
}
function brokenMessage(err, where) {
  const message = err?.message || String(err ?? 'неизвестная ошибка'), place = brokenPlace(err);
  return `Страница сломалась: ${message}${place ? ` (${place})` : ''}${where ? ` · ${where}` : ''}`;
}
const escState = s => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
function safeHtml(id, render, report) {
  try { return render(); } catch (err) {
    report?.(err, `карточка ${id}`);
    return `<section class="p-card broken" data-broken="${escState(id)}">Карточка ${escState(id)} не отрисовалась: ${escState(err?.message || err)}</section>`;
  }
}

const DRAFT_LINE = 90;
const draftLine = error => `${error.where}: ${error.message}`;
const clip = (text, size) => text.length > size ? text.slice(0, size - 1) + '…' : text;
function draftBanner(draft) {
  if (!draft?.total) return null;
  const errors = draft.errors || [];
  const shown = errors.slice(0, 10), rest = draft.total - shown.length;
  const lines = [...shown.map(draftLine), ...(rest > 0 ? [`и ещё ${rest}`] : [])];
  return { text: `Черновик с ошибками: ${draft.total}${errors.length ? ` · ${clip(draftLine(errors[0]), DRAFT_LINE)}` : ''}`, title: lines.join('\n') };
}
const draftRef = error => String(error?.where || '').match(/\b[SDA]-\d+-\d+\b/)?.[0] || null;

function lockedTestsHint(lock, items, verdicts) {
  if (!lock?.tests_locked) return [];
  const tests = items.filter(item => item.mode === 'pin' && item.section === 'tests' && !verdicts[item.id]?.v).length;
  if (!tests) return [];
  const forks = lock.open_forks || [], reworks = lock.open_reworks || [];
  const after = [forks.length && `подписи развилок: ${forks.join(', ')}`, reworks.length && `принятия переделок: ${reworks.join(', ')}`].filter(Boolean).join(' и ');
  const chosen = [...forks, ...reworks].some(id => verdicts[id]?.v && !verdicts[id].sent);
  return [`Карточки тестов (${tests}) откроются после ${after}`, ...(chosen ? ['Выбор по ним сделан, нажми «Отправить агенту»'] : [])];
}

function chatAdopted(local, remote, seen) {
  return Object.entries(remote || {}).filter(([id, v]) => v?.chat && v.v && !seen.has(`${id}@${v.at}`)
    && (!local[id]?.v || (!!local[id].at && local[id].at < (v.at || '')))).map(([id]) => id);
}
const isOpen = state => OPEN_STATUSES.includes(state.status);
const unsentIn = states => states.filter(state => state.status === 'unsent').length;
const taskFeed = items => [...items].sort((a, b) => (a.at || '').localeCompare(b.at || '') || Number(!!a.live) - Number(!!b.live));
const taskAnswerIn = (key, verdict, rounds) => rounds.find(r => r.round === verdict?.sent)?.response?.items?.find(i => i.id === key);
function taskFollowup(keys, verdicts, rounds) {
  const key = keys.findLast(k => taskAnswerIn(k, verdicts[k], rounds));
  return key ? { key, round: verdicts[key].sent } : null;
}

if (typeof module !== 'undefined') module.exports = { chatAdopted, taskFeed, taskFollowup, draftBanner, lockedTestsHint, draftRef, itemState, rewrittenBy, choicePending, answerIn, waitingIn, replyIn, isNotice, draftItem, followupOf, isOpen, unsentIn, scopeState, scopeLeft, scopeLifted, wordDiff, responderState, taskScreenShown, deniedChips, implementState, isNetworkError, isBug, brokenMessage, safeHtml, OPEN_STATUSES, JUDGE_WORDS, MUTATION_WORDS, pendingMutationHint, unsignedReason, RISK_CHOICE, VERIFY_CHOICE, checkableAssumption, verificationState, formulationSign };
