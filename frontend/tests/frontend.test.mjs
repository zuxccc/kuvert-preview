import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import ts from 'typescript';

async function importTs(name) {
  const input = readFileSync(new URL(`../src/${name}.ts`, import.meta.url), 'utf8');
  const { outputText } = ts.transpileModule(input, { compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ES2022 } });
  return import(`data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`);
}
const api = await importTs('api');
const helpers = await importTs('helpers');
const sending = await importTs('sending');
const timings=await importTs('performance');

test('startup token is consumed, stored only in session storage and removed from URL', () => {
  const values = new Map();
  globalThis.sessionStorage = { setItem: (key, value) => values.set(key, value), getItem: key => values.get(key), removeItem: key => values.delete(key) };
  let replacement;
  globalThis.history = { replaceState: (...args) => { replacement = args[2]; } };
  assert.equal(api.consumeToken({ hash: '#token=local-session', pathname: '/', search: '' }), 'local-session');
  assert.equal(replacement, '/');
  assert.equal(api.consumeToken({ hash: '', pathname: '/', search: '' }), 'local-session');
  api.forgetToken();
  assert.equal(values.size, 0);
});

test('no credentials or network request without local startup authorization', async () => {
  let called = false;
  globalThis.fetch = async () => { called = true; };
  await assert.rejects(api.request('', '/accounts', { method: 'POST', body: '{"password":"fake"}' }), error => error.status === 401);
  assert.equal(called, false);
});

test('API uses bearer, no cookies, no cache and never embeds secrets in URL', async () => {
  let recorded;
  globalThis.fetch = async (url, options) => { recorded = { url, options }; return { ok: true, json: async () => ({ accounts: [] }) }; };
  assert.deepEqual(await api.request('local-session', '/accounts'), { accounts: [] });
  assert.equal(recorded.url, '/api/accounts');
  assert.equal(recorded.options.headers.Authorization, 'Bearer local-session');
  assert.equal(recorded.options.credentials, 'omit');
  assert.equal(recorded.options.cache, 'no-store');
});

test('invalid session response produces actionable restart instruction', async () => {
  globalThis.fetch = async () => ({ ok: false, status: 401, json: async () => ({ detail: 'not leaked' }) });
  await assert.rejects(api.request('expired', '/session'), error => error.status === 401 && error.message.includes('терминала'));
});

test('network errors do not expose lower-level exception details', async () => {
  globalThis.fetch = async () => { throw new Error('private connection detail'); };
  await assert.rejects(api.request('session', '/accounts'), error => error.status === 0 && !error.message.includes('private'));
});

test('opaque account and chat IDs are escaped independently', () => {
  assert.equal(api.chatPath('a/b', 'chat?x#y'), '/accounts/a%2Fb/chats/chat%3Fx%23y');
});

test('malformed and missing email dates do not crash rendering', () => {
  assert.equal(helpers.displayTime('invalid'), 'Дата неизвестна');
  assert.equal(helpers.displayTime(null), 'Дата неизвестна');
});

test('attachment sizes and contact initials remain readable', () => {
  assert.equal(helpers.fileSize(0), '0 Б');
  assert.equal(helpers.fileSize(2048), '2 КБ');
  assert.equal(helpers.initials('  Анна Иванова '), 'АИ');
  assert.equal(helpers.initials(''), '?');
});

test('actual message component escapes body, subject, participants and attachment names', async () => {
  const { createRequire } = await import('node:module');
  const require = createRequire(new URL('../src/App.tsx', import.meta.url));
  const React = require('react');
  const { renderToStaticMarkup } = require('react-dom/server');
  // Export the existing component only inside the test module, without changing
  // production UI. Compile the actual TSX and render its React element tree.
  const input = readFileSync(new URL('../src/App.tsx', import.meta.url), 'utf8') + '\nexport { MessageBubble };';
  const { outputText } = ts.transpileModule(input, { compilerOptions: {
    target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS,
    jsx: ts.JsxEmit.ReactJSX, esModuleInterop: true,
  } });
  const module = { exports: {} };
  const uiModule={exports:{}};
  const uiOutput=ts.transpileModule(readFileSync(new URL('../src/ui.tsx',import.meta.url),'utf8'),{compilerOptions:{target:ts.ScriptTarget.ES2022,module:ts.ModuleKind.CommonJS,jsx:ts.JsxEmit.ReactJSX,esModuleInterop:true}}).outputText;
  new Function('require','module','exports',uiOutput)(require,uiModule,uiModule.exports);
  const visualModules = {};
  for (const file of ['Brand','appearance','Notification']) {
    const compiled = ts.transpileModule(readFileSync(new URL(`../src/${file}.tsx`,import.meta.url),'utf8'),{compilerOptions:{target:ts.ScriptTarget.ES2022,module:ts.ModuleKind.CommonJS,jsx:ts.JsxEmit.ReactJSX,esModuleInterop:true}}).outputText;
    const loaded={exports:{}};new Function('require','module','exports',compiled)(require,loaded,loaded.exports);visualModules['./'+file]=loaded.exports;
  }
  const localRequire = name => visualModules[name] || (name === './ui' ? uiModule.exports : name === './performance' ? timings : name === './api' ? api : name === './helpers' ? helpers : name === './sending' ? sending : ['./MailHtmlViewer','./DurableComposer', './OfflineRecovery', './WebAccountAccess','./DeveloperPanel','./RecoverySettings','./SecuritySettings','./PersonalMailSettings','./DeviceSettings'].includes(name) ? { default: () => null } : ['./preferences','./web-api','./web-recovery'].includes(name) ? {} : name === './recovery' ? {} : name === './messages' ? {} : require(name));
  new Function('require', 'module', 'exports', outputText)(localRequire, module, module.exports);
  const injection = '<img src="https://tracking.invalid/x" onerror="alert(1)">';
  const message = {
    id: 'synthetic', direction: 'incoming', subject: '<script>alert(1)</script>',
    body: injection, date: '2026-11-02T10:00:00+00:00',
    from: { email: 'alice@example.test', name: injection },
    to: [{ email: 'recipient@example.test', name: '' }], cc: [],
    attachments: [{ filename: injection, size: 10, content_type: 'text/plain' }],
    thread_id: 'synthetic-thread', message_id: '<message@example.test>',
    in_reply_to: null, references: [], in_inbox: true, unread: true,
  };
  const rendered = renderToStaticMarkup(React.createElement(module.exports.MessageBubble, { message, onReply: () => {} }));
  assert.ok(rendered.includes('&lt;script&gt;'));
  assert.ok(rendered.includes('&lt;img'));
  assert.ok(!rendered.includes('<script'));
  assert.ok(!rendered.includes('<img'));
  assert.ok(!rendered.includes('<iframe'));
});


const compose = { chatId: 'chat-a', body: 'Привет, это тест.', newTopic: false, subject: 'Новая тема', activeThreadId: 'thread-a', reply: null };

test('new topic request contains no ancestry from the previously selected thread', () => {
  const payload = sending.buildSendRequest('request', { ...compose, newTopic: true, reply: { id: 'old-message', thread_id: 'old-thread' } });
  assert.deepEqual(payload, { request_id: 'request', chat_id: 'chat-a', body: compose.body, mode: 'new', subject: 'Новая тема' });
  assert.ok(!('thread_id' in payload) && !('reply_message_id' in payload));
});

test('continue uses opaque thread identity and exact reply uses selected physical message', () => {
  assert.equal(sending.buildSendRequest('id', compose).thread_id, 'thread-a');
  const reply = sending.buildSendRequest('id', { ...compose, activeThreadId: 'other-thread', reply: { id: 'older-physical-message', thread_id: 'chosen-thread' } });
  assert.equal(reply.mode, 'reply');
  assert.equal(reply.reply_message_id, 'older-physical-message');
  assert.equal(reply.thread_id, 'chosen-thread');
});

test('empty or unselected composer never constructs a send request', () => {
  assert.throws(() => sending.buildSendRequest('id', { ...compose, activeThreadId: null }));
  assert.throws(() => sending.buildSendRequest('id', { ...compose, body: '  ' }));
  assert.equal(sending.buildSendRequest('id', { ...compose, newTopic: true, subject: '' }).subject, '');
  assert.throws(() => sending.buildSendRequest('id', { ...compose, newTopic: true, subject: 'one\r\nBcc: evil@example.test' }));
});

test('client cannot inject From, To or headers through the send payload', () => {
  const payload = sending.buildSendRequest('id', { ...compose, to: ['evil@example.test'], from: 'forged@example.test', references: ['old'] });
  assert.ok(!('to' in payload) && !('from' in payload) && !('references' in payload));
  assert.equal(payload.body, 'Привет, это тест.');
});

test('same topic names in different threads have different idempotency fingerprints', async () => {
  const a = sending.buildSendRequest('id-a', compose);
  const b = sending.buildSendRequest('id-b', { ...compose, activeThreadId: 'thread-b' });
  assert.notEqual(await sending.intentFingerprint(a), await sending.intentFingerprint(b));
  assert.equal(await sending.intentFingerprint(a), await sending.intentFingerprint({ ...a, request_id: 'other-request' }));
});

test('draft survives topic switches, errors, uncertainty and late acceptance of edited text', () => {
  const original = compose.body;
  sending.buildSendRequest('a', compose);
  sending.buildSendRequest('b', { ...compose, newTopic: true });
  assert.equal(compose.body, original);
  for (const status of ['failed', 'uncertain', 'in_flight', 'pending']) {
    assert.equal(sending.draftAfterResult(original, original, status, true), original);
  }
  assert.equal(sending.draftAfterResult('new typing', original, 'accepted', true), 'new typing');
  assert.equal(sending.draftAfterResult(original, original, 'accepted', false), original);
  assert.equal(sending.draftAfterResult(original, original, 'accepted', true), '');
});

test('in-flight request correlation survives reload without persisting body or password', async () => {
  const data = new Map();
  const storage = { getItem: key => data.get(key) || null, setItem: (key, value) => data.set(key, value), removeItem: key => data.delete(key) };
  const payload = sending.buildSendRequest('01234567-89ab-4cde-8fab-0123456789ab', compose);
  const pending = { request_id: payload.request_id, fingerprint: await sending.intentFingerprint(payload), status: 'in_flight' };
  sending.savePending('account/chat', pending, storage);
  const restored = sending.readPending('account/chat', storage);
  assert.equal(restored.request_id, pending.request_id);
  assert.equal(restored.status, 'unknown');
  assert.ok(!JSON.stringify([...data.values()]).includes(compose.body));
  assert.equal(sending.readPending('other/chat', storage), null);
  sending.savePending('account/chat', null, storage);
  assert.equal(sending.readPending('account/chat', storage), null);
});

test('corrupt saved correlation blocks a fresh send instead of discarding uncertainty', () => {
  const storage = { getItem: () => '{invalid' };
  assert.throws(() => sending.readPending('account/chat', storage), /Не отправляйте/);
});

test('synchronous guard blocks repeated Send presses before React state updates', async () => {
  const guard = new sending.SendGuard();
  let requests = 0;
  async function press() {
    if (!guard.begin()) return;
    try { requests++; await Promise.resolve(); }
    finally { guard.end(); }
  }
  await Promise.all([press(), press(), press()]);
  assert.equal(requests, 1);
  await press();
  assert.equal(requests, 2);
});

test('API preserves send outcome so SMTP ambiguity cannot become an automatic retry', async () => {
  const send = { id: 'outgoing', request_id: 'request', chat_id: 'chat', status: 'uncertain' };
  globalThis.fetch = async () => ({ ok: false, status: 502, json: async () => ({ detail: 'Неизвестный результат', send }) });
  await assert.rejects(api.request('session', '/accounts/account/send'), error => error.send.status === 'uncertain');
  assert.ok(sending.sendStatusText('uncertain').includes('Не отправляйте повторно'));
  assert.ok(sending.sendStatusText('accepted', true).includes('не подтверждены'));
});

test('unavailable correlation storage fails closed before a request can be reserved', () => {
  const storage = { setItem: () => { throw new Error('storage unavailable'); } };
  assert.throws(() => sending.savePending('account/chat', { request_id: 'id', fingerprint: 'hash', status: 'pending' }, storage), /storage unavailable/);
});


test('edited next draft retains text while accepted Reply/new-topic context can finish', async () => {
  const submitted = sending.buildSendRequest('id', { ...compose, newTopic: true });
  const edited = { ...submitted, body: 'Следующее сообщение' };
  assert.notEqual(await sending.intentFingerprint(submitted), await sending.intentFingerprint(edited));
  assert.equal(await sending.intentContextFingerprint(submitted), await sending.intentContextFingerprint(edited));
  assert.equal(sending.draftAfterResult(edited.body, submitted.body, 'accepted', false), edited.body);
  const changedTopic = { ...edited, subject: 'Другая тема' };
  assert.notEqual(await sending.intentContextFingerprint(submitted), await sending.intentContextFingerprint(changedTopic));
});


test('delayed POST followed by GET404 retries only the original UUID and unchanged intent', async () => {
  const data = new Map();
  const storage = { getItem: key => data.get(key) || null, setItem: (key, value) => data.set(key, value), removeItem: key => data.delete(key) };
  const original = sending.buildSendRequest('01234567-89ab-4cde-8fab-0123456789ab', { ...compose, selectionRevision: 7 });
  const pending = { request_id: original.request_id, fingerprint: await sending.intentFingerprint(original), status: 'unknown', selection_revision: 7 };
  // A GET404 says only that no reservation exists at that instant. Preserve
  // the delayed POST's durable client key and require an explicit same-key retry.
  sending.savePending('account/chat', { ...pending, retry_same_key: true }, storage);
  const restored = sending.readPending('account/chat', storage);
  const retry = await sending.retrySendRequest(restored, { ...compose, selectionRevision: 9 });
  assert.equal(retry.request_id, original.request_id);
  assert.equal(retry.selection_revision, 7);
  assert.equal(await sending.intentFingerprint(original), await sending.intentFingerprint({ ...original, selection_revision: 99 }));
  assert.equal(await sending.intentFingerprint(retry), pending.fingerprint);
  await assert.rejects(sending.retrySendRequest(restored, { ...compose, body: 'Изменённый текст' }), /восстановите исходный/);
  await assert.rejects(sending.retrySendRequest({ ...restored, retry_same_key: false }, compose), /Сначала проверьте/);
  assert.equal(sending.readPending('account/chat', storage).request_id, original.request_id);
});


function correlationStorage() {
  const values = new Map();
  return { getItem: key => values.get(key) || null, setItem: (key, value) => values.set(key, value), removeItem: key => values.delete(key) };
}
function queuedLocks() {
  const tails = new Map();
  return { request(name, callback) { const next = (tails.get(name) || Promise.resolve()).then(callback); tails.set(name, next.catch(() => {})); return next; } };
}
async function pendingFor(id) {
  return { request_id: id, fingerprint: await sending.intentFingerprint(sending.buildSendRequest(id, compose)), status: 'pending' };
}

test('parallel tabs that both first saw no record serialize claims into one UUID', async () => {
  const storage = correlationStorage(), locks = queuedLocks();
  assert.equal(sending.readPending('account/chat', storage), null);
  assert.equal(sending.readPending('account/chat', storage), null);
  const [a, b] = await Promise.all([
    pendingFor('01234567-89ab-4cde-8fab-0123456789ab'),
    pendingFor('11234567-89ab-4cde-8fab-0123456789ab'),
  ]);
  const results = await Promise.all([
    sending.claimPending('account/chat', a, storage, locks),
    sending.claimPending('account/chat', b, storage, locks),
  ]);
  assert.equal(results.filter(result => result.applied).length, 1);
  assert.equal(results[0].pending.request_id, results[1].pending.request_id);
  assert.equal(sending.readPending('account/chat', storage).request_id, results[0].pending.request_id);
});

test('late completion or error from A cannot erase or overwrite newer pending B', async () => {
  const storage = correlationStorage(), locks = queuedLocks();
  const a = await pendingFor('01234567-89ab-4cde-8fab-0123456789ab');
  const b = await pendingFor('11234567-89ab-4cde-8fab-0123456789ab');
  assert.equal((await sending.claimPending('account/chat', a, storage, locks)).applied, true);
  assert.equal((await sending.comparePending('account/chat', null, a.request_id, storage, locks)).applied, true);
  assert.equal((await sending.claimPending('account/chat', b, storage, locks)).applied, true);
  const lateAccepted = await sending.comparePending('account/chat', null, a.request_id, storage, locks);
  const lateError = await sending.comparePending('account/chat', { ...a, status: 'unknown' }, a.request_id, storage, locks);
  assert.equal(lateAccepted.applied, false);
  assert.equal(lateError.applied, false);
  assert.equal(lateAccepted.pending.request_id, b.request_id);
  assert.equal(sending.readPending('account/chat', storage).request_id, b.request_id);
});

test('missing Web Locks fails closed before creating a send reservation', async () => {
  const descriptor = Object.getOwnPropertyDescriptor(globalThis, 'navigator');
  Object.defineProperty(globalThis, 'navigator', { value: {}, configurable: true });
  try {
    const storage = correlationStorage();
    assert.equal(sending.supportsSendLock(), false);
    await assert.rejects(sending.claimPending('account/chat', await pendingFor('01234567-89ab-4cde-8fab-0123456789ab'), storage), /Отправка отключена/);
    assert.equal(sending.readPending('account/chat', storage), null);
  } finally { if (descriptor) Object.defineProperty(globalThis, 'navigator', descriptor); else delete globalThis.navigator; }
});


test('late accepted response without an owned reservation preserves even an identical new draft', async () => {
  const storage = correlationStorage(), locks = queuedLocks();
  const old = await pendingFor('01234567-89ab-4cde-8fab-0123456789ab');
  await sending.claimPending('account/chat', old, storage, locks);
  await sending.comparePending('account/chat', null, old.request_id, storage, locks);
  const late = await sending.comparePending('account/chat', null, old.request_id, storage, locks);
  assert.equal(late.applied, false);
  assert.equal(late.pending, null);
  assert.equal(sending.draftAfterResult(compose.body, compose.body, 'accepted', true, late.applied), compose.body);
});

test('Sent persistence failure never changes confirmed SMTP acceptance into send failure', () => {
  for (const state of ['pending', 'persisted', 'failed', 'uncertain']) {
    const label = sending.sendStatusText('accepted', false, state);
    assert.ok(label.includes('Принято SMTP'));
    assert.ok(!label.includes('Письмо не принято сервером'));
    assert.equal(sending.accepted('accepted'), true);
  }
  assert.ok(sending.sentStatusLabel('failed').includes('Не удалось подтвердить сохранение истории'));
  assert.ok(sending.sentStatusLabel('uncertain').includes('Не удалось подтвердить сохранение истории'));
  assert.equal(sending.sentStatusLabel('persisted'), 'История сохранена');
  assert.ok(sending.sendStatusText('accepted',false,'uncertain').includes('не повторяйте'));
});


test('history polling only tracks active accepted tasks and stops at terminal outcomes', () => {
  const pending = { status: 'accepted', sent_persistence: 'pending', sent_job_state: 'pending' };
  assert.equal(sending.historyPollingNeeded(pending), true);
  assert.equal(sending.historyPollingNeeded({ ...pending, sent_job_state: 'probing' }), true);
  for (const state of ['done', 'stopped', 'waiting_credentials', 'none'])
    assert.equal(sending.historyPollingNeeded({ ...pending, sent_job_state: state }), false);
  assert.equal(sending.historyPollingNeeded({ ...pending, sent_persistence: 'persisted' }), false);
  assert.equal(sending.historyPollingNeeded({ ...pending, status: 'uncertain' }), false);
});

test('late history status preserves newer send, message identity, draft and active thread', () => {
  const a = { request_id: 'A', status: 'accepted', sent_persistence: 'persisted', sent_job_state: 'done' };
  const late = { ...a, sent_persistence: 'pending', sent_job_state: 'probing' };
  assert.equal(sending.mergeHistoryRecord(a, late), a);
  const b = { ...late, request_id: 'B' };
  assert.equal(sending.mergeHistoryRecord(b, a), b);
  const message = { id: 'local:A', send_request_id: 'A', send_status: 'accepted', body: 'unchanged' };
  const detail = { messages: [message], active_thread_id: 'chosen', draft: 'new draft' };
  const updated = { ...detail, messages: detail.messages.map(m => sending.mergeHistoryMessage(m, a)) };
  assert.equal(updated.messages.length, 1);
  assert.equal(updated.messages[0].id, message.id);
  assert.equal(updated.messages[0].body, message.body);
  assert.equal(updated.messages[0].sent_persistence, 'persisted');
  assert.equal(updated.active_thread_id, 'chosen');
  assert.equal(updated.draft, 'new draft');
  assert.equal(sending.mergeHistoryMessage(updated.messages[0], late), updated.messages[0]);
  assert.equal(sending.mergeHistoryMessage(message, b), message);
});

test('history progress never claims an inactive task is running', () => {
  assert.ok(sending.sentStatusLabel('pending', false, 'pending', true).includes('Сохраняем историю'));
  assert.ok(!sending.sentStatusLabel('pending', false, 'pending', false).includes('Сохраняем историю'));
  assert.ok(!sending.sentStatusLabel('pending', false, 'stopped', true).includes('Сохраняем историю'));
  assert.ok(sending.sentStatusLabel('pending', false, 'waiting_credentials', true).includes('Подключите аккаунт'));
  assert.equal(sending.sentStatusLabel('persisted', false, 'done', true), 'История сохранена');
});

test('connection payload keeps explicit provider and secrets in POST body only', () => {
  assert.deepEqual(api.connectionPayload('mailru', ' test@example.test ', 'synthetic', false, false), {
    provider: 'mailru', email: 'test@example.test', password: 'synthetic', remember: false,
  });
  assert.deepEqual(api.connectionPayload('yandex', 'ignored', 'synthetic', true, true), {
    password: 'synthetic', remember: true,
  });
});

test('metadata-only mail is labelled as unavailable body rather than empty mail', () => {
  const text = helpers.messageBodyText({body: '', body_state: 'metadata_only', size_bytes: 10485761});
  assert.ok(text.includes('Тело письма не загружено'));
  assert.ok(text.includes('10 MiB'));
  assert.equal(helpers.messageBodyText({body: 'Legacy cached text'}), 'Legacy cached text');
  assert.equal(helpers.messageBodyText({body: ''}), 'Текстовая часть письма отсутствует.');
});

const draftHelpers = await importTs('drafts');
const recoveryHelpers = await importTs('recovery');
const messages = await importTs('messages');
test('durable draft locks unknown/accepted but retains confirmed-failed recovery', () => {
  assert.equal(draftHelpers.isLocked({ completed: 0, send: { status: 'failed' } }), false);
  for (const status of ['uncertain', 'in_flight', 'accepted']) assert.equal(draftHelpers.isLocked({ completed: 0, send: { status } }), true);
  assert.equal(draftHelpers.isLocked({ completed: 1, send: null }), true);
  assert.equal(draftHelpers.blankDraft().mode, 'new');
  assert.equal(draftHelpers.blankDraft('person@example.test', 'chat', 'thread').mode, 'continue');
});
test('error mapper never displays native or remote exception text', () => {
  assert.ok(messages.errorText(new Error('RAW SYNTHETIC SECRET')).startsWith('Не удалось'));
  assert.ok(!messages.errorText(new Error('RAW SYNTHETIC SECRET')).includes('SECRET'));
  assert.ok(messages.errorText({ code: 'draft_revision_conflict' }).includes('другой вкладке'));
});
test('API discards arbitrary backend detail and retains safe code and SMTP outcome', async () => {
  globalThis.fetch = async () => ({ ok: false, status: 409, json: async () => ({ detail: 'RAW SECRET', code: 'draft_revision_conflict', send: { request_id: 'id', status: 'uncertain' } }) });
  await assert.rejects(api.request('session', '/accounts/account/drafts'), error => !error.message.includes('SECRET') && error.code === 'draft_revision_conflict' && error.send.status === 'uncertain');
});
test('invalid successful JSON response is safely unknown, never a SMTP rejection', async () => {
  globalThis.fetch = async () => ({ ok: true, json: async () => { throw new SyntaxError('PRIVATE'); } });
  await assert.rejects(api.request('session', '/accounts/account/send'), error => error.status === 0 && !error.message.includes('PRIVATE'));
});
test('recovery retention detects expired and future records', () => {
  const now = Date.now();
  assert.equal(recoveryHelpers.validRecovery({ updated: now }, now), true);
  assert.equal(recoveryHelpers.validRecovery({ updated: now - 15 * 86400000 }, now), false);
  assert.equal(recoveryHelpers.validRecovery({ updated: now + 120000 }, now), false);
});
test('unavailable native IndexedDB rejects visibly instead of pretending persistence', async () => {
  await assert.rejects(recoveryHelpers.recoveries('account'));
});

test('actual durable composer renders alias contexts without choosing or rewriting a legacy selection', async () => {
  const { createRequire } = await import('node:module');
  const require = createRequire(new URL('../src/DurableComposer.tsx', import.meta.url));
  const React = require('react');
  const { renderToStaticMarkup } = require('react-dom/server');
  const input = readFileSync(new URL('../src/DurableComposer.tsx', import.meta.url), 'utf8');
  const { outputText } = ts.transpileModule(input, { compilerOptions: {
    target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS,
    jsx: ts.JsxEmit.ReactJSX, esModuleInterop: true,
  } });
  const module = { exports: {} };
  const uiModule={exports:{}};
  const uiOutput=ts.transpileModule(readFileSync(new URL('../src/ui.tsx',import.meta.url),'utf8'),{compilerOptions:{target:ts.ScriptTarget.ES2022,module:ts.ModuleKind.CommonJS,jsx:ts.JsxEmit.ReactJSX,esModuleInterop:true}}).outputText;
  new Function('require','module','exports',uiOutput)(require,uiModule,uiModule.exports);
  const dependencies = { './ui':uiModule.exports, './api': api, './drafts': draftHelpers, './recovery': recoveryHelpers, './messages': messages, './sending': sending };
  new Function('require', 'module', 'exports', outputText)(name => dependencies[name] || require(name), module, module.exports);
  const rawRu = 'synthetic-contact@yandex.ru', rawCom = 'synthetic-contact@yandex.com';
  const detail = { chat: { id: 'old-ru', kind: 'personal', participants: [rawRu, rawCom], addresses: [rawRu, rawCom], legacy_chat_ids: ['old-ru', 'old-com'] },
    requested_chat_id: 'old-com', active_thread_id: 'thread-com', selection_revision: 4, selection_conflict: true,
    threads: [{ id: 'thread-ru', subject: 'Same' }, { id: 'thread-com', subject: 'Same' }],
    messages: [], legacy_contexts: [{ chat_id: 'old-ru', address: rawRu, active_thread_id: 'thread-ru', selection_revision: 2 }, { chat_id: 'old-com', address: rawCom, active_thread_id: 'thread-com', selection_revision: 4 }] };
  const before = JSON.stringify(detail);
  const html = renderToStaticMarkup(React.createElement(module.exports.default, { token: 'synthetic',
    account: { id: 'account', email: 'owner@mail.ru' }, accounts: [], session: {}, initial:{...draftHelpers.blankDraft(rawCom,'old-com'),topic_chosen:true}, detail, onAccepted: () => {}, onCopy: () => {} }));
  assert.ok(html.includes('Адрес нового письма'));
  assert.ok(html.includes('aria-busy="true"'));
  assert.ok(html.includes('readonly=""'));
  assert.ok(html.includes(rawCom) && html.includes(rawRu));
  assert.ok(html.includes('disabled'));
  const compact = renderToStaticMarkup(React.createElement(module.exports.default, { token:'synthetic', account:{id:'account',email:'owner@mail.ru'}, accounts:[],session:{},detail:{...detail,selection_conflict:false},onAccepted:()=>{},onCopy:()=>{} }));
  assert.ok(!compact.includes('Аккаунт отправителя'));
  assert.ok(!compact.includes('aria-label="Получатель"'));
  assert.ok(!compact.includes('aria-label="Тема письма"'));
  assert.ok(compact.includes('Тема переписки'));
  assert.equal(JSON.stringify(detail), before);
});

const preferences = await importTs('preferences');
test('draft user content excludes provider context but keeps new-recipient partial input', () => {
  const existing = { ...draftHelpers.blankDraft('peer@example.test','chat','thread'), subject:'Provider subject' };
  assert.equal(draftHelpers.hasUserContent(existing), false);
  assert.equal(draftHelpers.hasUserContent({ ...existing, mode:'reply', reply_message_id:'physical' }), false);
  assert.equal(draftHelpers.hasUserContent({ ...existing, body:'Текст' }), true);
  assert.equal(draftHelpers.hasUserContent({ ...existing, mode:'new',subject:'Новая тема' }), true);
  assert.equal(draftHelpers.hasUserContent(draftHelpers.blankDraft('new@example.test')),true);
  assert.equal(draftHelpers.hasUserContent({ ...draftHelpers.blankDraft(),subject:'Тема' }),true);
});
test('section preferences contain only opaque account keys and validated section enums', () => {
  const values = new Map(); const storage = { getItem:key => values.get(key), setItem:(key,value) => values.set(key,value) };
  preferences.writeSection('account-a','dialogs',storage);
  preferences.writeSection('account-b','inbox',storage);
  assert.equal(preferences.readSection('account-a',storage),'dialogs');
  assert.equal(preferences.readSection('account-b',storage),'inbox');
  values.set('email-messenger-section:account-a','unknown');
  assert.equal(preferences.readSection('account-a',storage),'inbox');
  assert.equal(preferences.readSection('missing',storage),'inbox');
  assert.equal(preferences.readSection('missing',{getItem(){throw new Error('blocked');}}),'inbox');
});

const { outputText: webText } = ts.transpileModule(readFileSync(new URL('../src/web-api.ts',import.meta.url),'utf8'),{compilerOptions:{target:ts.ScriptTarget.ES2022,module:ts.ModuleKind.ES2022}});
const { outputText: apiText } = ts.transpileModule(readFileSync(new URL('../src/api.ts',import.meta.url),'utf8'),{compilerOptions:{target:ts.ScriptTarget.ES2022,module:ts.ModuleKind.ES2022}});
const apiUrl=`data:text/javascript;base64,${Buffer.from(apiText).toString('base64')}`;
const {outputText:timingText}=ts.transpileModule(readFileSync(new URL('../src/performance.ts',import.meta.url),'utf8'),{compilerOptions:{target:ts.ScriptTarget.ES2022,module:ts.ModuleKind.ES2022}});
const timingUrl=`data:text/javascript;base64,${Buffer.from(timingText).toString('base64')}`;
const webApi=await import(`data:text/javascript;base64,${Buffer.from(webText.replace("from './api'",`from '${apiUrl}'`).replace("from './performance'",`from '${timingUrl}'`)).toString('base64')}`);

test('Web transport uses cookie/CSRF and never local bearer, storage or caller headers',async()=>{
 let seen;
 globalThis.fetch=async(url,options)=>{seen={url,options};return{headers:new Headers(),ok:true,json:async()=>({ok:true})};};
 const web=webApi.createWebTransport('user-a','session-a','synthetic-csrf',()=>assert.fail('not expired'));
 await web.request('/accounts/a/sync',{method:'POST',body:'{}',headers:{Authorization:'Bearer must-not-pass'}});
 assert.equal(seen.url,'/mail/accounts/a/sync');assert.equal(seen.options.credentials,'same-origin');assert.equal(seen.options.cache,'no-store');
 assert.equal(seen.options.headers['X-EM-Session'],'session-a');assert.equal(seen.options.headers['X-CSRF-Token'],'synthetic-csrf');assert.equal(seen.options.headers.Authorization,undefined);
 assert.equal(webApi.webCapabilities.sending_enabled,false);web.dispose();
});

test('disposed Web session ignores late unauthorized response and cannot invalidate next session',async()=>{
 let release,signal;let invalidated=0;
 globalThis.fetch=async(url,options)=>{signal=options.signal;return new Promise(resolve=>release=resolve);};
 const web=webApi.createWebTransport('a','old','csrf',()=>invalidated++);
 const result=web.request('/accounts');web.dispose();assert.equal(signal.aborted,true);
 release({headers:new Headers(),ok:false,status:401,json:async()=>({code:'session_expired'})});
 await assert.rejects(result);assert.equal(invalidated,0);
 await assert.rejects(web.request('/accounts'));
});

test('Web transport differentiates session, permission, CAS and unsafe exception responses',async()=>{
 let invalidated=0;
 for(const [status,code] of [[403,'permission_denied'],[409,'permission_conflict'],[401,'session_expired']]){
  globalThis.fetch=async()=>({headers:new Headers(),ok:false,status,json:async()=>({code,detail:'private backend exception'})});
  const web=webApi.createWebTransport('a','s','csrf',()=>invalidated++);
  await assert.rejects(web.request('/accounts'),error=>error.status===status&&!error.message.includes('private'));
  web.dispose();
 }
 assert.equal(invalidated,1);
});

test('Web entry cannot address local bootstrap or reuse an aborted request',async()=>{
 let calls=0;globalThis.fetch=async()=>{calls++;return{headers:new Headers(),ok:true,json:async()=>({})};};
 const web=webApi.createWebTransport('a','s','csrf',()=>{});
 await assert.rejects(web.request('/session'));assert.equal(calls,0);
 const controller=new AbortController();controller.abort();await assert.rejects(web.request('/accounts',{signal:controller.signal}));web.dispose();
});

test('recovery factory preserves M1 names and separates Web owner/workspace channels',async()=>{
 const recovery=await importTs('recovery');
 assert.equal(recovery.localRecovery.channel,'email-messenger-drafts');
 assert.equal(recovery.localRecovery.events.deleted,'drafts-deleted');
 const a=recovery.createRecoveryStore('web:a:ws-a','web:a:ws-a','web:a:ws-a');
 const b=recovery.createRecoveryStore('web:b:ws-b','web:b:ws-b','web:b:ws-b');
 assert.notEqual(a.channel,b.channel);assert.notEqual(a.events.deleted,b.events.deleted);
});


test('rotated Web cookie retries a read once in same family but never repeats send',async()=>{
 let calls=0;globalThis.fetch=async(_url,options)=>{calls++;assert.equal(options.headers['X-EM-Session'],'family-a');return calls===1?{headers:new Headers(),ok:false,status:409,json:async()=>({code:'credential_rotated'})}:{headers:new Headers(),ok:true,status:200,json:async()=>({ok:true})};};
 const transport=webApi.createWebTransport('a','family-a','csrf',()=>assert.fail('no invalidation'));
 assert.equal((await transport.request('/accounts')).ok,true);assert.equal(calls,2);
 calls=0;await assert.rejects(transport.request('/accounts/a/drafts/d/send',{method:'POST',body:'{}'}));assert.equal(calls,1);transport.dispose();
});


test('draft CAS retry after cookie rotation keeps identical mutation/body; other writes never retry',async()=>{
 const body=JSON.stringify({mutation_id:'12345678-1234-1234-1234-123456789abc',expected_revision:3,content:{body:'synthetic'}});
 let calls=[];globalThis.fetch=async(_path,options)=>{calls.push(options.body);return calls.length===1?{headers:new Headers(),ok:false,status:409,json:async()=>({code:'credential_rotated'})}:{headers:new Headers(),ok:true,status:200,json:async()=>({revision:4})};};
 const transport=webApi.createWebTransport('a','same-family','csrf',()=>assert.fail('no invalidation'));
 assert.equal((await transport.request('/accounts/a/drafts/d',{method:'PUT',body})).revision,4);assert.deepEqual(calls,[body,body]);
 calls=[];await assert.rejects(transport.request('/accounts/a/permissions/mail_send',{method:'PUT',body:'{}'}));assert.equal(calls.length,1);transport.dispose();
});


test('Web preflight renewal completes before fetch and disposal prevents old-user fetch',async()=>{
 let release,calls=0;globalThis.fetch=async()=>{calls++;return{headers:new Headers(),ok:true,json:async()=>({ok:true})};};
 const gate=new Promise(resolve=>release=resolve);const transport=webApi.createWebTransport('a','family','csrf',()=>assert.fail('no expiry'),()=>gate);
 const pending=transport.request('/accounts');await Promise.resolve();assert.equal(calls,0);transport.dispose();release();await assert.rejects(pending);assert.equal(calls,0);
 const current=webApi.createWebTransport('b','new-family','csrf',()=>{},async()=>{});assert.equal((await current.request('/accounts')).ok,true);assert.equal(calls,1);current.dispose();
});


test('numeric performance diagnostics are bounded, allowlisted and clearable',()=>{
 timings.clearTimings();for(let i=0;i<100;i++)timings.recordTiming('sync',i,'auth;dur=3, body_secret;dur=4');
 const snapshot=timings.timingSnapshot();assert.equal(snapshot.length,75);assert.deepEqual(snapshot[0].server,{auth:3});
 timings.recordTiming('email@example.test',1);assert.equal(timings.timingSnapshot().length,75);
 timings.clearTimings();assert.equal(timings.timingSnapshot().length,0);
});

test('Desktop workspace transport pins generation and drops previous-profile replies', async () => {
 const {createRequire}=await import('node:module');const require=createRequire(new URL('../src/desktop.ts',import.meta.url));
 const output=ts.transpileModule(readFileSync(new URL('../src/desktop.ts',import.meta.url),'utf8'),{compilerOptions:{target:ts.ScriptTarget.ES2022,module:ts.ModuleKind.CommonJS}}).outputText;
 const module={exports:{}};new Function('require','module','exports',output)(name=>name==='./api'?api:require(name),module,module.exports);
 const before=globalThis.window,requests=[];let release;
 globalThis.window={__TAURI__:{core:{invoke(command,args){requests.push({command,...args});return args.workspaceGeneration===1?new Promise(resolve=>release=resolve):Promise.resolve({status:200,body:{accounts:['bob']}});}}}};
 try {const alice=module.exports.desktopMailContext('profile-alice',1);const late=alice.request('/accounts');alice.dispose();const bob=module.exports.desktopMailContext('profile-bob',2);release({status:200,body:{accounts:['alice']}});await assert.rejects(late,error=>error.name==='AbortError');assert.deepEqual(await bob.request('/accounts'),{accounts:['bob']});await assert.rejects(alice.request('/accounts'),error=>error.name==='AbortError');assert.deepEqual(requests.map(r=>r.workspaceGeneration),[1,2]);assert(!JSON.stringify(requests).includes('Bearer'));
 globalThis.window={__TAURI__:{core:{invoke:async()=>{throw new Error('synthetic internal details');}}}};
 await assert.rejects(bob.request('/accounts'),error=>error.status===0&&error.code==='desktop_engine_unavailable'&&error.message===module.exports.desktopUnavailable);
 await assert.rejects(module.exports.desktopIdentity('/identity/status'),error=>error.code==='desktop_engine_unavailable');
} finally {globalThis.window=before;}
});


test('shared notices escape backend text and announce meaningful state without colour alone',async()=>{
 const {createRequire}=await import('node:module');const require=createRequire(new URL('../src/Notification.tsx',import.meta.url));
 const {renderToStaticMarkup}=require('react-dom/server');const React=require('react');const loaded={exports:{}};
 const output=ts.transpileModule(readFileSync(new URL('../src/Notification.tsx',import.meta.url),'utf8'),{compilerOptions:{target:ts.ScriptTarget.ES2022,module:ts.ModuleKind.CommonJS,jsx:ts.JsxEmit.ReactJSX}}).outputText;
 new Function('require','module','exports',output)(require,loaded,loaded.exports);
 for(const tone of ['info','success','warning','error']){
  const html=renderToStaticMarkup(React.createElement(loaded.exports.default,{tone,onDismiss:()=>{}},'<script>private backend text</script>'));
  assert(html.includes(`role="${tone==='error'||tone==='warning'?'alert':'status'}"`));
  assert(html.includes('<strong>'));assert(html.includes('aria-hidden="true"'));assert(html.includes('&lt;script&gt;'));assert(!html.includes('<script>'));
  assert(html.includes('Закрыть уведомление'));
 }
});


test('session dates reject epoch, missing, malformed, millisecond and implausible values without inventing a date', () => {
  const now=Date.UTC(2026,11,3,12);
  for(const value of [undefined,null,0,1,-1,NaN,Infinity,'1760000000','invalid',{},now,now/1000+3600]) {
    assert.equal(helpers.sessionStartedLabel(value,now),'Дата входа недоступна');
  }
  const label=helpers.sessionStartedLabel(Date.UTC(2026,11,2,9)/1000,now);
  assert(label.startsWith('вход '));assert(label.includes('2026'));assert(!label.includes('1970'));
});

test('mail display normalizes line endings without collapsing authored spaces, quotes or blank lines',()=>{
 assert.equal(helpers.messageBodyText({body:'a\r\n\r\n> цитата\rb  c &lt;'}),'a\n\n> цитата\nb  c &lt;');
 const doc=helpers.mailHtmlDocument('<p>safe</p>');
 assert(doc.includes("default-src 'none'"));assert(doc.includes("img-src data:"));assert(doc.includes('form-action'));
});

test('onboarding has a dedicated deadline; timeout and late success never repeat POST',async()=>{
 const originalSet=globalThis.setTimeout,originalClear=globalThis.clearTimeout;
 const deadlines=[];let calls=0,release,signal;
 globalThis.setTimeout=(callback,ms)=>{const entry={callback,ms};deadlines.push(entry);return entry;};
 globalThis.clearTimeout=()=>{};
 const transport=webApi.createWebTransport('a','family','csrf',()=>{});
 try{
  globalThis.fetch=async(_url,options)=>{calls++;signal=options.signal;return new Promise(resolve=>release=resolve);};
  const pending=transport.request('/onboard',{method:'POST',body:'{}'});
  assert.equal(deadlines.at(-1).ms,90000);
  deadlines.at(-1).callback();assert.equal(signal.aborted,true);
  release({headers:new Headers(),ok:true,json:async()=>({id:'late-account'})});
  await assert.rejects(pending);assert.equal(calls,1);
  globalThis.fetch=async()=>({headers:new Headers(),ok:true,json:async()=>({state:'connected',id:'late-account'})});
  assert.deepEqual(await webApi.inspectOnboarding(transport,'owner@example.test','yandex'),{state:'connected',id:'late-account'});
  assert.equal(deadlines.at(-1).ms,15000);
  await transport.request('/accounts');assert.equal(deadlines.at(-1).ms,15000);
 }finally{transport.dispose();globalThis.setTimeout=originalSet;globalThis.clearTimeout=originalClear;}
});

test('onboarding reconciliation sends no credentials and rejects stale session results',async()=>{
 let release,calls=[];
 globalThis.fetch=async(url,options)=>{calls.push({url,body:options.body});return new Promise(resolve=>release=resolve);};
 const transport=webApi.createWebTransport('alice','old-family','csrf',()=>assert.fail('stale expiry'));
 const pending=webApi.inspectOnboarding(transport,' owner@example.test ','mailru');
 assert.deepEqual(JSON.parse(calls[0].body),{email:'owner@example.test',provider:'mailru'});
 transport.dispose();release({headers:new Headers(),ok:true,json:async()=>({state:'connected',id:'alice-only'})});
 await assert.rejects(pending);assert.equal(calls.length,1);
});

test('onboarding timeout during renewal preflight never starts POST after late renewal',async()=>{
 const originalSet=globalThis.setTimeout,originalClear=globalThis.clearTimeout;
 let timer,release,calls=0;
 globalThis.setTimeout=(callback,ms)=>{assert.equal(ms,90000);timer=callback;return 1;};globalThis.clearTimeout=()=>{};
 globalThis.fetch=async()=>{calls++;assert.fail('preflight timed out before POST');};
 const transport=webApi.createWebTransport('a','family','csrf',()=>{},()=>new Promise(resolve=>release=resolve));
 try{
  const pending=transport.request('/onboard',{method:'POST',body:'{}'});await Promise.resolve();
  timer();await assert.rejects(pending);release();await Promise.resolve();assert.equal(calls,0);
 }finally{transport.dispose();globalThis.setTimeout=originalSet;globalThis.clearTimeout=originalClear;}
});

test('sync timeout is scoped to explicit refresh and lost ACK is not retried',async()=>{
 const originalSet=globalThis.setTimeout,originalClear=globalThis.clearTimeout;
 let abort,deadline,calls=0;
 globalThis.setTimeout=(callback,ms)=>{abort=callback;deadline=ms;return 1;};globalThis.clearTimeout=()=>{};
 globalThis.fetch=async(_path,options)=>{calls++;return new Promise((_resolve,reject)=>options.signal.addEventListener('abort',()=>reject(new DOMException('timeout','AbortError'))));};
 const transport=webApi.createWebTransport('a','s','csrf',()=>{});
 try{
  const pending=transport.request('/accounts/a/sync',{method:'POST',body:'{}'});assert.equal(deadline,120000);abort();
  await assert.rejects(pending,error=>error.code==='request_timeout');assert.equal(calls,1);
  globalThis.fetch=async()=>({headers:new Headers(),ok:true,json:async()=>({state:'running'})});
  await transport.request('/accounts/a/sync-status');assert.equal(deadline,15000);
 }finally{transport.dispose();globalThis.setTimeout=originalSet;globalThis.clearTimeout=originalClear;}
});

test('legacy blocked-image projections become compact without changing stored body',()=>{
 const html='<p>Текст</p><span>[Изображение заблокировано]</span>';
 const doc=helpers.mailHtmlDocument(html);
 assert(doc.includes('class="blocked-image"'));assert(doc.includes('aria-label="Изображение заблокировано"'));
 assert.equal(html,'<p>Текст</p><span>[Изображение заблокировано]</span>');
});

test('HTML measurement accepts only matching opaque child, exact size schema and bounded integer values',()=>{
 const source={},id='00000000-0000-4000-8000-000000000001';
 const event={source,origin:'null',data:{id,height:900,width:700}};
 assert.deepEqual(helpers.acceptMailMeasurement(event,source,id),{height:900,width:700});
 for(const change of [{source:{}},{origin:'https://example.test'},{data:null},{data:[]},{data:{id,height:1,width:1,url:'https://example.test'}},{data:{id:'stale',height:1,width:1}},...[-1,0,1.5,NaN,Infinity,1000001,'900'].map(height=>({data:{id,height,width:700}})),...[-1,0,100001,'700'].map(width=>({data:{id,height:900,width}}))])assert.equal(helpers.acceptMailMeasurement({...event,...change},source,id),null);
 assert.equal(helpers.acceptMailMeasurement(event,null,id),null);
});

test('bounded display guard never changes source and never admits sender script in a hash-enabled document',()=>{
 assert(helpers.htmlDisplayAllowed('<p>Кириллица</p>'.repeat(4096)));
 for(const content of ['<p>x</p>'.repeat(4097),'<div>'.repeat(65)+'x'+'</div>'.repeat(65),'x'.repeat(3*1024*1024+1),'<script integrity="sha256-same">bad()</script>','<meta http-equiv="refresh">']){
  const doc=helpers.mailHtmlDocument(content,'light','00000000-0000-4000-8000-000000000001');
  assert(!helpers.htmlDisplayAllowed(content));assert(doc.includes(helpers.MAIL_DISPLAY_NOTICE));assert(!doc.includes(content));
 }
 const doc=helpers.mailHtmlDocument('<p>Safe</p>','light','00000000-0000-4000-8000-000000000001');
 assert(doc.includes("script-src '"+helpers.MAIL_MEASURER_HASH+"'"));
 assert(doc.includes("script-src-attr 'none'"));assert.equal(doc.split('<script>').length,2);
 assert.equal(helpers.mailHtmlDocument('<p>Safe</p>','light','invalid').includes('<script>'),false);
});

test('fixed reporter coalesces stable layout, bounds height-feedback bursts and permits normal width changes',async()=>{
 const {runInNewContext}=await import('node:vm');
 function simulate(changeWidth){
  const messages=[],frames=[];let callback,disconnected=false,height=100,width=300,clock=0;
  const root={get scrollHeight(){return height;},get scrollWidth(){return width;},getBoundingClientRect:()=>({height}),addEventListener:()=>{}};
  const parent={postMessage:data=>messages.push(data)},window={parent,ResizeObserver:true};
  class Observer{constructor(cb){callback=cb;}observe(){}disconnect(){disconnected=true;}}
  runInNewContext(helpers.MAIL_MEASURER,{window,document:{querySelector:()=>({content:'00000000-0000-4000-8000-000000000001'}),getElementById:()=>root},ResizeObserver:Observer,requestAnimationFrame:cb=>frames.push(cb),performance:{now:()=>clock}});
  frames.shift()();callback();frames.shift()();assert.equal(messages.length,1);
  for(let i=0;i<200;i++){height++;if(changeWidth)width++;clock+=16;callback();while(frames.length)frames.shift()();}
  return {messages,disconnected};
 }
 const feedback=simulate(false);assert(feedback.disconnected);assert.equal(feedback.messages.at(-1).height,1000000);
 const resize=simulate(true);assert.equal(resize.disconnected,false);assert.equal(resize.messages.length,201);
});
