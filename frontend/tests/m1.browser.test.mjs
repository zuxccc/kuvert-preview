import {profileAction,recovery,deleteDraft} from './navigation.cjs';
// Actual DOM + native IndexedDB. All mail/API results are synthetic route fixtures.
// No HTTP server or mailbox is required. Run after npm run build.
import { test, after } from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { resolve } from 'node:path';
let browser;
let unavailable;
try {
  const engine=process.env.KUVERT_BROWSER_ENGINE||'chromium';
  if(!['chromium','firefox'].includes(engine))throw new Error('Unsupported browser engine');
  const drivers=await import('playwright');
  browser=await drivers[engine].launch({headless:true,...(engine==='chromium'&&process.env.KUVERT_BROWSER_CHANNEL?{channel:process.env.KUVERT_BROWSER_CHANNEL}:{})});
} catch {
  unavailable = `BLOCKED: Playwright ${process.env.KUVERT_BROWSER_ENGINE||'chromium'} unavailable; install a browser in a permitted isolated test environment.`;
  if (process.env.REQUIRE_M1_BROWSER === '1') throw new Error(unavailable);
}
after(async () => { await browser?.close(); });
const account = { id: 'synthetic-account', email: 'owner@example.test', provider: 'yandex', credential_available: true,
  coverage: 'partial', freshness: 'current', limit: 50, error: null };
async function setup(options = {}) {
  const context = await (options.browser||browser).newContext();
  if (options.noIdb) await context.addInitScript(() => Object.defineProperty(window, 'indexedDB', { get: () => { throw new Error('synthetic blocked storage'); } }));
  const state = { webAuthorized:true, loseAck: false, accounts: [account, { ...account, id: 'second-account', email: 'second@example.test', provider: 'mailru' }], drafts: new Map(), sends: new Map(), calls: [], outcome: 'accepted', offline: false, hold: null, outgoing: false };
  if(options.webReal)state.accounts=state.accounts.map(row=>({...row,workspace_id:'workspace-a'}));
  if (options.aliases) {
    state.outgoing = true;
    const raw = ['synthetic-contact@yandex.ru', 'synthetic-contact@yandex.com'];
    state.aliasDetail = { chat: { id: 'old-ru', title: 'Контакт Яндекса', kind: 'personal', participants: raw, addresses: raw, legacy_chat_ids: ['old-ru', 'old-com'] },
      messages: [], requested_chat_id: 'old-ru', active_thread_id: 'thread-ru', selection_revision: 0, selection_conflict: true,
      threads: [{ id: 'thread-ru', subject: 'Одинаковая тема' }, { id: 'thread-com', subject: 'Одинаковая тема' }],
      legacy_contexts: [{ chat_id: 'old-ru', address: raw[0], active_thread_id: 'thread-ru', selection_revision: 0 }, { chat_id: 'old-com', address: raw[1], active_thread_id: 'thread-com', selection_revision: 0 }], coverage: 'partial' };
    for (let i = 0; i < 2; i++) {
      const id = `00000000-0000-4000-8000-00000000000${i}`;
      state.drafts.set(id, { account_id: account.id, draft_id: id, revision: 1, completed: 0, active_request: null, send: null,
        context_key: i ? 'chat:old-com' : 'chat:old-ru', content: { recipient_text: raw[i], subject: 'Одинаковая тема', body: i ? 'Черновик COM' : 'Черновик RU', mode: 'reply',
          chat_id: i ? 'old-com' : 'old-ru', compose_thread_id: i ? 'thread-com' : 'thread-ru', reply_message_id: i ? 'message-com' : 'message-ru', selection_revision: 0 } });
    }
  }
  state.tombstones = new Map();
  state.deletions = new Map();
  if (options.existing) {
    state.outgoing = true;
    state.aliasDetail = { chat: { id:'personal-test',title:'Обычный контакт',kind:'personal',participants:['new@example.test'],addresses:['new@example.test'],legacy_chat_ids:['personal-test'] },
      requested_chat_id:'personal-test', messages:[], threads:[{id:'thread-a',subject:'Тема A'},{id:'thread-b',subject:'Тема B'}], active_thread_id:'thread-a',selection_revision:0,coverage:'partial' };
  }
  const respond = (route, data, status = 200) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(data) });
  await context.route('http://localhost:9876/**', async route => {
    const url = new URL(route.request().url());
    if(options.webReal){
      if(url.pathname==='/auth/options')return respond(route,{remember_me:false});
      if(url.pathname==='/auth/sessions')return respond(route,{sessions:[{id:'family-a',current:true,created:1,expires:Date.now()/1000+3600}]});
      if(url.pathname==='/auth/session')return respond(route,{profile:{id:'owner-a',status:'active',created:1},session:{id:'family-a',assurance:'mfa',expires:Date.now()/1000+3600},csrf_token:'synthetic-csrf'});
      if(url.pathname==='/mail/capabilities')return respond(route,{synthetic_accounts:false,read_only:false,real_read_accounts:true,network_authorized:true,real_sending:true});
      if(url.pathname.endsWith('/permissions'))return respond(route,{permissions:['interactive_read','mail_send','sent_persistence'].map(purpose=>({purpose,enabled:true,epoch:1}))});
    }
    const apiPath=options.webReal?url.pathname.replace(/^\/mail(?=\/)/,'/api'):url.pathname;
    if (url.pathname === '/seed') return route.fulfill({contentType:'text/html',body:'<!doctype html><html><body></body></html>'});
    if (!apiPath.startsWith('/api/')) {
      const path = url.pathname === '/' ? options.webReal?'web.html':'index.html' : url.pathname.slice(1);
      const type = path.endsWith('.js') ? 'text/javascript' : path.endsWith('.css') ? 'text/css' : path.endsWith('.svg') ? 'image/svg+xml' : 'text/html';
      return route.fulfill({ contentType: type, body: await readFile(resolve('dist', path)) });
    }
    if (state.offline) return respond(route, { code: 'offline' }, 503);
    const path = apiPath;
    const method = route.request().method();
    const body = route.request().postDataJSON();
    state.calls.push({ path, method, body });
    const scope = path.match(/\/accounts\/([^/]+)/)?.[1];
    if (path === '/api/session') return respond(route, { sending_enabled: true, secret_storage: 'memory', providers: [], automatic_sent_accounts: [] });
    if (path === '/api/accounts') return respond(route, { accounts: state.accounts });
    if (path.endsWith('/chats') && state.aliasDetail) return respond(route, { chats: [{ ...state.aliasDetail.chat, last_activity: '2026-11-18T12:00:00Z', last_message: 'История', unread_count: 0 }] });
    if (path.endsWith('/chats')) return respond(route, { chats: state.outgoing ? [{ id: 'personal-test', title: 'new@example.test', kind: 'personal', participants: ['new@example.test'], last_activity: '2026-11-18T12:00:00Z', last_message: 'Текст', unread_count: 0 }] : [] });
    if (path.endsWith('/active-thread') && method === 'PUT') { state.aliasDetail.active_thread_id = body.thread_id; state.aliasDetail.selection_revision++; return respond(route,{active_thread_id:body.thread_id,selection_revision:state.aliasDetail.selection_revision}); }
    if (path.includes('/chats/') && state.aliasDetail) { if(state.holdDetail){state.onHeldDetail?.();await state.holdDetail;} return respond(route, state.aliasDetail); }
    if (path.includes('/chats/')) return respond(route, { chat: { id: 'personal-test', title: 'new@example.test', kind: 'personal', participants: ['new@example.test'] }, messages: [], threads: [], active_thread_id: null, selection_revision: 0, coverage: 'partial' });
    const eligible = row => !row.completed && (!row.send || row.send.status === 'failed');
    if (path.endsWith('/draft-deletion-preview')) return respond(route, { items: [...state.drafts.values()].filter(row => row.account_id === scope && eligible(row)).map(row => ({draft_id:row.draft_id,expected_revision:row.revision})) });
    function remove(item) {
      state.tombstones.set(`${scope}/${item.draft_id}`,item.expected_revision);
      const row = state.drafts.get(item.draft_id); if (row) row.completed = 2;
    }
    if (path.endsWith('/draft-deletions')) {
      if (state.rejectDelete) return respond(route,{code:'draft_revision_conflict'},409);
      if (state.deletions.has(body.operation_id)) return respond(route,state.deletions.get(body.operation_id));
      if (body.items.some(item => { const row = state.drafts.get(item.draft_id); return row ? row.account_id !== scope || row.revision !== item.expected_revision || !eligible(row) : item.expected_revision !== 0; })) return respond(route,{code:'draft_revision_conflict'},409);
      body.items.forEach(remove); const result = {deleted:body.items}; state.deletions.set(body.operation_id,result); return respond(route,result);
    }
    if (path.endsWith('/drafts')) return respond(route, { drafts: [...state.drafts.values()].filter(x => x.account_id === scope && !x.completed).map(x => ({ ...x, content: undefined, subject: x.content.subject, recipient: x.content.recipient_text })), next_offset: null });
    const match = path.match(/\/drafts\/([^/]+)(\/send)?$/);
    if (match) {
      const id = match[1]; const current = state.drafts.get(id);
      if (state.tombstones.has(`${scope}/${id}`)) return respond(route,{code:'draft_deleted'},410);
      if (method === 'DELETE') {
        const expected = Number(url.searchParams.get('expected_revision'));
        if (state.rejectDelete || (current ? current.account_id !== scope || current.revision !== expected || !eligible(current) : expected !== 0)) return respond(route,{code:'draft_revision_conflict'},409);
        const item = {draft_id:id,expected_revision:expected}; remove(item); return respond(route,{deleted:[item]});
      }
      if (match[2]) {
        if (state.hold) await state.hold;
        const send = { id: 'local', request_id: body.request_id, status: state.outcome, chat_id: 'personal-test', sent_persistence: 'pending' };
        state.sends.set(body.request_id, send); current.active_request = body.request_id; current.send = send;
        if (state.outcome === 'accepted') { current.completed = 1; state.outgoing = true; }
        if (state.loseAck) return route.abort();
        return respond(route, { send }, 202);
      }
      if (method === 'GET') {
        const snapshot = current ? structuredClone(current) : null;
        if (state.holdDraftRead && current) await state.holdDraftRead;
        return respond(route, snapshot || { code: 'draft_not_found' }, snapshot ? 200 : 404);
      }
      if (method === 'PUT') {
        if (state.holdSave && body.content.body === state.delayedBody) await state.holdSave;
        if (state.tombstones.has(`${scope}/${id}`)) return respond(route,{code:'draft_deleted'},410);
        if ((current?.revision || 0) !== body.expected_revision) return respond(route, { code: 'draft_revision_conflict' }, 409);
        const value = { account_id: scope, draft_id: id, revision: (current?.revision || 0) + 1,
          content: body.content, active_request: current?.active_request || null, send: current?.send || null,
          completed: 0, context_key: body.content.chat_id ? `chat:${body.content.chat_id}` : `new:${id}` };
        state.drafts.set(id, value); return respond(route, value);
      }
    }
    const sendId = path.match(/\/sends\/([^/]+)/)?.[1];
    if (sendId) return respond(route, state.sends.has(sendId) ? { send: state.sends.get(sendId) } : {}, state.sends.has(sendId) ? 200 : 404);
    return respond(route, {}, 404);
  });
  const page = await context.newPage();
  if(options.webReal)page.on('dialog',dialog=>void dialog.accept());
  if (options.seedV1) {
    await page.goto('http://localhost:9876/seed');
    await page.evaluate(async () => {
      const db = await new Promise((resolve,reject) => { const req=indexedDB.open('email-messenger-draft-recovery',1); req.onupgradeneeded=()=>req.result.createObjectStore('edits',{keyPath:'key'}); req.onsuccess=()=>resolve(req.result); req.onerror=reject; });
      await new Promise((resolve,reject) => { const tx=db.transaction('edits','readwrite'); tx.objectStore('edits').put({key:'synthetic-account/00000000-0000-4000-8000-000000000099/old-browser',account:'synthetic-account',draft:'00000000-0000-4000-8000-000000000099',writer:'old-browser',sequence:1,revision:0,updated:Date.now(),content:{recipient_text:'new@example.test',subject:'Старый черновик',body:'До обновления',mode:'new',chat_id:null,compose_thread_id:null,reply_message_id:null,selection_revision:null}});tx.oncomplete=resolve;tx.onerror=reject; });db.close();
    });
  }
  await page.goto('http://localhost:9876/#token=synthetic-session');
  if(options.webReal&&!options.noRecovery)await recovery(page);
  if (options.aliases || options.existing) { await page.getByRole('button', { name: options.aliases ? /Контакт Яндекса/ : /Обычный контакт/ }).click(); if (options.existing) await page.waitForFunction(() => !document.querySelector('[aria-label="Черновик сообщения"]')?.readOnly); return { page, context, state }; }
  await page.getByRole('button', { name: 'Новая переписка', exact: true }).click();
  await page.getByRole('textbox', { name: 'Получатель', exact: true }).waitFor();
  await page.waitForFunction(() => !document.querySelector('[aria-label="Черновик сообщения"]').readOnly);
  return { page, context, state };
}
async function saved(page) {
  await page.waitForFunction(() => document.querySelector('.durable-composer')?.getAttribute('data-draft-state') === 'saved');
}
async function fill(page) {
  await page.getByRole('textbox', { name: 'Получатель', exact: true }).fill('new@example.test');
  await page.getByRole('textbox', { name: 'Тема письма' }).fill('Тема M1');
  await page.getByRole('textbox', { name: 'Черновик сообщения' }).fill('Не потерять текст');
}
const options = { skip: unavailable, timeout: 20000 };
test('M1 DOM: flush current debounce, spinner, double click, no Sent wait', options, async () => {
  const { page, context, state } = await setup();
  let release; state.hold = new Promise(resolve => { release = resolve; });
  await fill(page);
  await page.getByRole('button', { name: 'Отправить сообщение', exact: true }).click();
  await page.locator('.send-spinner').waitFor();
  assert.equal(await page.getByRole('button', { name: 'Отправляется', exact: true }).isDisabled(), true);
  await page.waitForFunction(() => document.querySelector('[aria-label="Отправляется"]')?.getAttribute('aria-busy') === 'true');
  assert.equal([...state.drafts.values()][0].content.body, 'Не потерять текст');
  release();
  await page.waitForFunction(() => !document.querySelector('.send-spinner'));
  assert.equal(state.calls.filter(x => x.path.endsWith('/send')).length, 1);
  await context.close();
});
test('M1 DOM: confirmed failed retains editable text and survives reload', options, async () => {
  const { page, context, state } = await setup(); state.outcome = 'failed';
  const text = 'Не потерять текст';
  const editor = () => page.getByRole('textbox', { name: 'Черновик сообщения' });
  async function loaded() {
    // DOM existence is not draft hydration. Wait on the application loading
    // contract, then assert content independently (never wait for the answer).
    await page.waitForFunction(() => {
      const area = document.querySelector('[aria-label="Черновик сообщения"]');
      return area && area.closest('section')?.getAttribute('aria-busy') === 'false' && !area.readOnly;
    });
  }
  try {
    await fill(page);
    assert.equal(await editor().inputValue(), text); // before Send
    await page.getByRole('button', { name: 'Отправить сообщение', exact: true }).click();
    await page.getByText('Не удалось отправить письмо. Оно сохранено в черновиках', { exact: true }).waitFor();
    await loaded();
    assert.equal(await editor().inputValue(), text); // immediately after confirmed failure
    assert.equal(await editor().isEditable(), true);
    const saved = [...state.drafts.values()][0];
    assert.equal(saved.content.body, text);
    assert.equal(saved.content.subject, 'Тема M1');
    assert.equal(saved.content.recipient_text, 'new@example.test');
    assert.equal(saved.send.status, 'failed');
    assert.equal(saved.completed, 0);
    const source = structuredClone(saved);

    // Reopening without a page reload also loads the exact persisted draft.
    await page.getByRole('button', { name: 'Вернуться к перепискам', exact: true }).click();
    await page.getByRole('button', { name: 'Черновики', exact: true }).click();
    await page.getByRole('button', { name: 'Тема M1 · new@example.test', exact: true }).click();
    await loaded();
    assert.equal(await editor().inputValue(), text);

    // Deterministic delayed GET reproduces the original race: a newly mounted
    // textarea exists before the stored body arrives. It must be read-only.
    let release;
    state.holdDraftRead = new Promise(resolve => { release = resolve; });
    await page.reload();
    await page.getByRole('button', { name: 'Черновики', exact: true }).click();
    await page.getByRole('button', { name: 'Тема M1 · new@example.test', exact: true }).click();
    await editor().waitFor();
    try {
      assert.equal(await editor().inputValue(), ''); // loading placeholder, not lost persisted data
      assert.equal(await editor().isEditable(), false);
      assert.equal(await editor().evaluate(e => e.closest('section').getAttribute('aria-busy')), 'true');
      assert.deepEqual(state.drafts.get(saved.draft_id), source); // no empty autosave
    } finally { state.holdDraftRead = null; release(); }
    await loaded();
    assert.equal(await editor().inputValue(), text); // original acceptance assertion retained
    assert.equal(await editor().isEditable(), true);
    assert.deepEqual(state.drafts.get(saved.draft_id), source);

    // Only explicit retry after authoritative failed is allowed.
    state.outcome = 'accepted';
    await page.getByRole('button', { name: 'Отправить сообщение', exact: true }).click();
    await page.waitForFunction(() => !document.querySelector('.new-conversation'));
    assert.equal(state.calls.filter(x => x.path.endsWith('/send')).length, 2);
    assert.equal(state.drafts.get(saved.draft_id).content.body, text);
    assert.equal(state.drafts.get(saved.draft_id).send.status, 'accepted');
  } finally { await context.close(); }
});
test('M1 DOM + native IDB: backend offline then reload recovers exact local input', options, async () => {
  const { page, context, state } = await setup();
  state.offline = true; await fill(page);
  await page.waitForFunction(async () => {
    const db = await new Promise(resolve => { const r = indexedDB.open('email-messenger-draft-recovery'); r.onsuccess = () => resolve(r.result); });
    const rows = await new Promise(resolve => { const r = db.transaction('edits').objectStore('edits').getAll(); r.onsuccess = () => resolve(r.result); }); db.close();
    return rows.some(x => x.content.body === 'Не потерять текст');
  });
  await page.reload(); await page.getByRole('button', { name: 'Открыть локальную версию' }).click();
  assert.equal(await page.getByRole('textbox', { name: 'Локальный сохранённый текст' }).inputValue(), 'Не потерять текст');
  assert.equal(state.calls.filter(x => x.path.endsWith('/send')).length, 0);
  await context.close();
});
test('M1 DOM: uncertain is read-only, no automatic retry', options, async () => {
  const { page, context, state } = await setup(); state.outcome = 'uncertain';
  await fill(page); await page.getByRole('button', { name: 'Отправить сообщение', exact: true }).click();
  await page.getByText('Не удалось подтвердить отправку. Письмо сохранено, но повторная отправка пока недоступна', { exact: true }).waitFor();
  assert.equal(await page.getByRole('textbox', { name: 'Черновик сообщения' }).getAttribute('readonly'), '');
  assert.equal(await page.getByRole('button', { name: 'Отправить сообщение', exact: true }).isDisabled(), true);
  assert.equal(state.calls.filter(x => x.path.endsWith('/send')).length, 1);
  await context.close();
});
test('M1 DOM: two tabs expose CAS conflict without silent overwrite', options, async () => {
  const { page, context, state } = await setup(); await fill(page);
  await saved(page);
  const second = await context.newPage(); await second.goto('http://localhost:9876/#token=synthetic-session');
  await second.getByRole('button', { name: 'Черновики', exact: true }).click();
  await second.getByRole('button', { name: 'Тема M1 · new@example.test', exact: true }).click();
  await page.getByRole('textbox', { name: 'Черновик сообщения' }).fill('Версия первой вкладки');
  await saved(page);
  await second.getByRole('textbox', { name: 'Черновик сообщения' }).fill('Версия второй вкладки');
  await second.getByText('Черновик изменён в другой вкладке. Выберите вариант восстановления.', { exact: true }).waitFor();
  assert.equal([...state.drafts.values()][0].content.body, 'Версия первой вкладки');
  await context.close();
});
test('M1 DOM: reduced-motion spinner is static and fixed size', options, async () => {
  const { page, context, state } = await setup(); await page.emulateMedia({ reducedMotion: 'reduce' });
  let release; state.hold = new Promise(resolve => { release = resolve; });
  await fill(page); const before = await page.locator('.send-button').boundingBox();
  await page.getByRole('button', { name: 'Отправить сообщение', exact: true }).click();
  await page.locator('.send-spinner').waitFor();
  assert.equal(await page.locator('.send-spinner').evaluate(e => getComputedStyle(e).animationName), 'none');
  const after = await page.locator('.send-button').boundingBox();
  assert.equal(before.width, after.width); assert.equal(before.height, after.height);
  release(); await context.close();
});
test('M1 DOM: lost accepted HTTP ACK resolves from same journal without second Send', options, async () => {
  const { page, context, state } = await setup(); state.loseAck = true;
  await fill(page); await page.getByRole('button', { name: 'Отправить сообщение', exact: true }).click();
  await page.getByText('Не удалось подтвердить отправку. Письмо сохранено, но повторная отправка пока недоступна', { exact: true }).waitFor();
  await page.getByRole('button', { name: 'Проверить результат', exact: true }).click();
  await page.waitForFunction(() => !document.querySelector('.new-conversation'));
  assert.equal(state.calls.filter(x => x.path.endsWith('/send')).length, 1);
  await context.close();
});
test('M1 DOM: switching account during Send cannot move old text/result', options, async () => {
  const { page, context, state } = await setup(); let release;
  state.hold = new Promise(resolve => { release = resolve; });
  await fill(page); await page.getByRole('button', { name: 'Отправить сообщение', exact: true }).click();
  await page.locator('.send-spinner').waitFor();
  await page.getByRole('combobox', { name: 'Почтовый аккаунт', exact: true }).selectOption('second-account');
  release(); await page.waitForTimeout(100);
  assert.equal(await page.getByRole('combobox', { name: 'Почтовый аккаунт', exact: true }).inputValue(), 'second-account');
  assert.equal(state.calls.filter(x => x.path.includes('/second-account/') && x.path.endsWith('/send')).length, 0);
  assert.equal(await page.locator('textarea').count(), 0);
  await context.close();
});
test('M1 DOM: IDB failure is visible and SQLite save is still available', options, async () => {
  const { page, context, state } = await setup({ noIdb: true });
  await fill(page);
  await saved(page);
  assert.ok((await page.getByRole('alert').allTextContents()).join(' ').includes('восстановление недоступно'));
  assert.equal([...state.drafts.values()][0].content.body, 'Не потерять текст');
  await context.close();
});
test('M1 DOM + IDB: unresolved recovery cannot be bypassed by opening server version', options, async () => {
  const { page, context, state } = await setup(); state.outcome = 'uncertain';
  await fill(page); await page.getByRole('button', { name: 'Отправить сообщение', exact: true }).click();
  await page.getByText('Не удалось подтвердить отправку. Письмо сохранено, но повторная отправка пока недоступна', { exact: true }).waitFor();
  await page.reload(); await page.getByRole('button', { name: 'Черновики', exact: true }).click();
  await page.getByRole('button', { name: 'Тема M1 · new@example.test', exact: true }).click();
  await page.getByRole('button', { name: 'Открыть версию приложения', exact: true }).click();
  assert.equal(await page.getByRole('button', { name: 'Отправить сообщение', exact: true }).isDisabled(), true);
  assert.equal(await page.getByRole('textbox', { name: 'Черновик сообщения' }).getAttribute('readonly'), '');
  assert.equal(state.calls.filter(x => x.path.endsWith('/send')).length, 1);
  await context.close();
});
test('M1 DOM: stale saved editor cannot send a newer unseen version from another tab', options, async () => {
  const { page, context, state } = await setup(); await fill(page);
  await saved(page);
  const stored = [...state.drafts.values()][0];
  stored.revision += 1; stored.content = { ...stored.content, body: 'Изменено в другой вкладке' };
  await page.getByRole('button', { name: 'Отправить сообщение', exact: true }).click();
  await page.getByText('Черновик изменён в другой вкладке. Выберите вариант восстановления.', { exact: true }).waitFor();
  assert.equal(state.calls.filter(x => x.path.endsWith('/send')).length, 0);
  assert.equal(await page.getByRole('textbox', { name: 'Черновик сообщения' }).inputValue(), 'Не потерять текст');
  await context.close();
});
test('CONTACT-ALIAS DOM: automatic view preserves two independent legacy drafts and raw destinations', options, async () => {
  const { page, context, state } = await setup({ aliases: true });
  let dialogs = 0; page.on('dialog', dialog => { dialogs++; void dialog.dismiss(); });
  await page.getByRole('heading', { name: 'Выберите черновик' }).waitFor();
  await page.getByRole('button', { name: 'Одинаковая тема · synthetic-contact@yandex.com', exact: true }).click();
  await page.waitForFunction(() => document.querySelector('[aria-label="Черновик сообщения"]')?.value === 'Черновик COM');
  assert.equal(await page.locator('.compose-destination').textContent(), 'Ответ: synthetic-contact@yandex.com');
  await page.getByRole('combobox', { name: 'Черновик контакта' }).selectOption('00000000-0000-4000-8000-000000000000');
  await page.waitForFunction(() => document.querySelector('[aria-label="Черновик сообщения"]')?.value === 'Черновик RU');
  assert.equal(await page.locator('.compose-destination').textContent(), 'Ответ: synthetic-contact@yandex.ru');
  assert.equal(state.drafts.size, 2);
  assert.equal(state.calls.filter(x => x.path.endsWith('/send')).length, 0);
  assert.equal(dialogs, 0); // no confirmation of standard alias equivalence
  await context.close();
});

test('POLISH DOM: delete existing-chat draft immediately creates a usable new editor', options, async () => {
  const {page,context,state} = await setup({existing:true});
  try {
    await page.getByRole('textbox',{name:'Черновик сообщения'}).fill('Удаляемый текст'); await saved(page);
    const old = [...state.drafts.values()][0];
    page.on('dialog',dialog => void dialog.accept());
    await deleteDraft(page);
    await page.waitForFunction(id => { const root=document.querySelector('.durable-composer'); const area=root?.querySelector('textarea'); return root?.getAttribute('data-draft-id') !== id && area && !area.readOnly; },old.draft_id);
    assert.equal(await page.getByRole('textbox',{name:'Черновик сообщения'}).inputValue(),'');
    await page.getByRole('textbox',{name:'Черновик сообщения'}).fill('Новый текст'); await saved(page);
    assert.equal(state.drafts.get(old.draft_id).completed,2);
    const fresh=[...state.drafts.values()].find(row=>!row.completed);
    assert.notEqual(fresh.draft_id,old.draft_id); assert.equal(fresh.content.body,'Новый текст');
    const response=await page.evaluate(async ({id,content})=>(await fetch(`/api/accounts/synthetic-account/drafts/${id}`,{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({expected_revision:0,mutation_id:crypto.randomUUID(),content})})).status,{id:old.draft_id,content:old.content});
    assert.equal(response,410);
  } finally {await context.close();}
});
test('POLISH DOM: selecting context alone does not create drafts; existing chat stays compact',options,async()=>{
  const {page,context,state}=await setup({existing:true});
  try {
    await page.clock.install();
    assert.equal(await page.getByRole('combobox',{name:'Аккаунт отправителя'}).count(),0);
    assert.equal(await page.getByRole('textbox',{name:'Получатель',exact:true}).count(),0);
    assert.equal(await page.getByRole('textbox',{name:'Тема письма'}).count(),0);
    const choice=page.getByRole('combobox',{name:'Тема переписки'});
    const choiceAck = page.waitForResponse(response=>response.url().endsWith('/active-thread')&&response.request().method()==='PUT');
    await choice.selectOption('thread-b');
    await choiceAck;
    await choice.selectOption('__new__');
    await page.getByRole('textbox',{name:'Тема письма'}).waitFor();
    await page.clock.runFor(4000);
    assert.equal(state.drafts.size,0);
    assert.equal(state.calls.filter(row=>row.method==='PUT'&&row.path.includes('/drafts/')).length,0);
    await page.getByRole('textbox',{name:'Тема письма'}).fill('Моя новая тема'); await saved(page);
    assert.equal([...state.drafts.values()][0].content.subject,'Моя новая тема');
  }finally{await context.close();}
});
test('POLISH DOM: delete failure leaves body and editor available',options,async()=>{
  const {page,context,state}=await setup({existing:true});
  try {
    await page.getByRole('textbox',{name:'Черновик сообщения'}).fill('Не удалять при ошибке');await saved(page);
    const old=[...state.drafts.values()][0];state.rejectDelete=true;page.on('dialog',dialog=>void dialog.accept());
    await deleteDraft(page);
    await page.getByRole('alert').filter({hasText:'другой вкладке'}).waitFor();
    assert.equal(await page.getByRole('textbox',{name:'Черновик сообщения'}).inputValue(),'Не удалять при ошибке');
    assert.equal(await page.getByRole('textbox',{name:'Черновик сообщения'}).isEditable(),true);
    assert.equal(state.drafts.get(old.draft_id).completed,0);
  }finally{await context.close();}
});
test('POLISH DOM: bulk delete is account-scoped and preserves uncertain operations',options,async()=>{
  const {page,context,state}=await setup();
  try {
    await fill(page);await saved(page); const current=[...state.drafts.values()][0];
    state.drafts.set('foreign',{...structuredClone(current),draft_id:'foreign',account_id:'second-account'});
    state.drafts.set('uncertain',{...structuredClone(current),draft_id:'uncertain',active_request:'pending',send:{request_id:'pending',status:'uncertain'}});
    await page.getByRole('button',{name:'Черновики',exact:true}).click();
    let confirmation='';page.on('dialog',dialog=>{confirmation=dialog.message();void dialog.accept();});
    await page.getByRole('button',{name:'Удалить все',exact:true}).click();
    await page.waitForFunction(id=>document.querySelector('.durable-composer')?.getAttribute('data-draft-id')!==id,current.draft_id);
    assert.ok(confirmation.includes(': 1?'));
    assert.equal(state.drafts.get(current.draft_id).completed,2);
    assert.equal(state.drafts.get('foreign').completed,0);
    assert.equal(state.drafts.get('uncertain').completed,0);
    assert.equal(state.calls.filter(row=>row.path.endsWith('/send')).length,0);
    assert.equal(await page.getByRole('textbox',{name:'Черновик сообщения'}).isEditable(),true);
  }finally{await context.close();}
});
test('POLISH DOM: subjectless new mail sends and section preference survives reload',options,async()=>{
  const {page,context,state}=await setup();
  try {
    await page.getByRole('textbox',{name:'Получатель',exact:true}).fill('new@example.test');
    await page.getByRole('textbox',{name:'Черновик сообщения'}).fill('Без темы');
    await page.getByRole('button',{name:'Отправить сообщение',exact:true}).click();
    await page.waitForFunction(()=>!document.querySelector('.new-conversation'));
    assert.equal([...state.drafts.values()][0].content.subject,'');
    await page.reload();
    await page.waitForFunction(()=>document.querySelector('.rail-sections [aria-label="Диалоги"]')?.getAttribute('aria-pressed')==='true');
    assert.equal(await page.getByRole('button',{name:'Диалоги',exact:true}).getAttribute('aria-pressed'),'true');
    assert.equal(state.calls.filter(row=>row.path.endsWith('/send')).length,1);
    await page.getByRole('combobox',{name:'Почтовый аккаунт',exact:true}).selectOption('second-account');
    await page.waitForFunction(()=>document.querySelector('.rail-sections [aria-label="Входящие"]')?.getAttribute('aria-pressed')==='true');
    await page.getByRole('combobox',{name:'Почтовый аккаунт',exact:true}).selectOption('synthetic-account');
    await page.waitForFunction(()=>document.querySelector('.rail-sections [aria-label="Диалоги"]')?.getAttribute('aria-pressed')==='true');
  }finally{await context.close();}
});
test('POLISH DOM: deletion in another tab preserves newer local text and blocks stale autosave',options,async()=>{
  const {page,context,state}=await setup();let release;
  try {
    await fill(page);await saved(page);const original=[...state.drafts.values()][0];
    const second=await context.newPage();await second.goto('http://localhost:9876/#token=synthetic-session');
    await second.getByRole('button',{name:'Черновики',exact:true}).click();
    await second.getByRole('button',{name:'Тема M1 · new@example.test',exact:true}).click();
    await second.waitForFunction(()=>!document.querySelector('[aria-label="Черновик сообщения"]')?.readOnly);
    const dialogPromise=second.waitForEvent('dialog');
    const deleting=deleteDraft(second);
    const dialog=await dialogPromise;
    state.delayedBody='Более новый локальный текст';state.holdSave=new Promise(resolve=>{release=resolve;});
    await page.getByRole('textbox',{name:'Черновик сообщения'}).fill(state.delayedBody);
    await page.waitForFunction(async()=>{
      const db=await new Promise(resolve=>{const req=indexedDB.open('email-messenger-draft-recovery');req.onsuccess=()=>resolve(req.result);});
      const rows=await new Promise(resolve=>{const req=db.transaction('edits').objectStore('edits').getAll();req.onsuccess=()=>resolve(req.result);});db.close();
      return rows.some(row=>row.content.body==='Более новый локальный текст');
    });
    await dialog.accept();await deleting;
    await page.getByRole('alert').filter({hasText:'удалён в другой вкладке'}).waitFor();
    release();
    assert.equal(await page.getByRole('textbox',{name:'Черновик сообщения'}).inputValue(),state.delayedBody);
    assert.equal(state.drafts.get(original.draft_id).completed,2);
    assert.equal(await page.getByRole('button',{name:'Сохранить отдельную копию',exact:true}).isVisible(),true);
  }finally{release?.();await context.close();}
});
test('POLISH DOM: native IDB v1 upgrade retains offline recovery text',options,async()=>{
  const {page,context,state}=await setup({seedV1:true});
  try {
    await page.getByRole('button',{name:'Черновики',exact:true}).click();
    await page.getByRole('button',{name:'Локальное восстановление',exact:true}).click();
    await page.getByRole('button',{name:'Восстановить локальные изменения',exact:true}).click();
    await saved(page);
    assert.equal(await page.getByRole('textbox',{name:'Черновик сообщения'}).inputValue(),'До обновления');
    assert.equal(state.drafts.get('00000000-0000-4000-8000-000000000099').content.body,'До обновления');
    assert.equal(await page.evaluate(async()=>{const db=await new Promise(resolve=>{const req=indexedDB.open('email-messenger-draft-recovery');req.onsuccess=()=>resolve(req.result);});const version=db.version;db.close();return version;}),2);
    assert.equal(state.calls.filter(row=>row.path.endsWith('/send')).length,0);
  }finally{await context.close();}
});


test('UX-001 DOM: accepted existing-chat send keeps composer mounted while refresh is pending',options,async()=>{
 const {page,context,state}=await setup({existing:true});let release;
 try{
  await page.getByRole('combobox',{name:'Тема переписки'}).selectOption('__new__');await page.getByRole('textbox',{name:'Черновик сообщения'}).fill('Без мигания');await saved(page);
  await page.evaluate(()=>{window.originalComposer=document.querySelector('.durable-composer');window.originalHistory=document.querySelector('.message-history');});
  const captured=new Promise(resolve=>state.onHeldDetail=resolve);state.holdDetail=new Promise(resolve=>release=resolve);
  await page.getByRole('button',{name:'Отправить сообщение',exact:true}).click();await captured;
  assert.equal(await page.evaluate(()=>window.originalComposer.isConnected&&window.originalHistory.isConnected),true);
  assert.equal(await page.locator('.chat-row').count(),1);
  release();state.holdDetail=null;
  await page.waitForFunction(()=>{const box=document.querySelector('[aria-label="Черновик сообщения"]');return box&&!box.readOnly&&box.value==='';});
  await page.getByRole('textbox',{name:'Черновик сообщения'}).fill('Следующее сообщение');await saved(page);
  assert.equal(await page.getByRole('textbox',{name:'Черновик сообщения'}).inputValue(),'Следующее сообщение');
 }finally{release?.();await context.close();}
});


test('N2-C2 Web DOM: shared real-mail composer retains source on uncertain and never retries automatically',options,async()=>{
 const {page,context,state}=await setup({webReal:true});
 try{
  state.outcome='uncertain';await fill(page);await saved(page);
  await page.getByRole('button',{name:'Отправить сообщение',exact:true}).click();
  await page.getByRole('alert').filter({hasText:'подтвердить'}).first().waitFor();
  assert.equal(state.calls.filter(row=>row.path.endsWith('/send')).length,1);
  assert.equal(await page.getByRole('textbox',{name:'Черновик сообщения'}).inputValue(),'Не потерять текст');
  assert.equal(await page.getByRole('textbox',{name:'Черновик сообщения'}).isEditable(),false);
  await page.reload();await recovery(page);
  await page.getByRole('button',{name:'Черновики',exact:true}).click();
  await page.getByRole('button',{name:/Тема M1/}).first().click();
  await saved(page);
  assert.equal(await page.getByRole('textbox',{name:'Черновик сообщения'}).inputValue(),'Не потерять текст');
  assert.equal(await page.getByRole('textbox',{name:'Черновик сообщения'}).isEditable(),false);
  assert.equal(state.calls.filter(row=>row.path.endsWith('/send')).length,1);
  assert(!state.calls.some(row=>row.path.includes('synthetic-scenario')));
 }finally{await context.close();}
});

test('N2-C2 Web DOM: accepted Send refresh preserves existing composer node',options,async()=>{
 const {page,context,state}=await setup({webReal:true,existing:true});let release;
 try{
  await page.getByRole('combobox',{name:'Тема переписки'}).selectOption('__new__');await page.getByRole('textbox',{name:'Черновик сообщения'}).fill('Web без мигания');await saved(page);
  await page.evaluate(()=>window.originalComposer=document.querySelector('.durable-composer'));
  const captured=new Promise(resolve=>state.onHeldDetail=resolve);state.holdDetail=new Promise(resolve=>release=resolve);
  await page.getByRole('button',{name:'Отправить сообщение',exact:true}).click();await captured;
  assert.equal(await page.evaluate(()=>window.originalComposer.isConnected),true);
  assert.equal(await page.locator('.chat-row').count(),1);assert.equal(state.calls.filter(row=>row.path.endsWith('/send')).length,1);
 }finally{release?.();await context.close();}
});

export {setup,saved,browser};
