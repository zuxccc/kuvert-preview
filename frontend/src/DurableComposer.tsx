import {Menu} from './ui';
import { useEffect, useRef, useState } from 'react';
import { accountPath, ApiError, request as localRequest } from './api';
import { blankDraft, FAILURE_MESSAGE, isLocked, UNKNOWN_MESSAGE, hasUserContent } from './drafts';
import type { Draft, DraftContent, DraftSummary } from './drafts';
import { localRecovery } from './recovery';
import type { ComposerIO } from './compose-io';
import type { RecoveryRecord } from './recovery';
import { errorText } from './messages';
import { readPending, comparePending } from './sending';
import type { PendingSend } from './sending';
import type { Account, ChatDetail, Message, SendRecord, SendResponse, Session } from './types';

interface Props {
  io?: ComposerIO;
  token: string; account: Account; accounts: Account[]; session: Session | null;
  detail?: ChatDetail | null; draftId?: string; reply?: Message | null;
  onAccepted: (send: SendRecord) => void; onCopy: (account: string, content: DraftContent) => void;
  initial?: DraftContent;
}
interface Editor {
  id: string; revision: number; content: DraftContent; seq: number; saved: number;
  writer: string; pending?: { seq: number; mutation: string; expected: number; content: DraftContent };
  attempt?: string;
}
function failure(send:SendRecord){return send.reason_code==='personal_send_rate_limited'?'Лимит отправки: интервал 5 секунд, до 20 попыток в час на аккаунт. Письмо осталось в черновиках.':FAILURE_MESSAGE;}
export default function DurableComposer(props: Props) {
  const bodyInput=useRef<HTMLTextAreaElement>(null);
  const { token, account, detail } = props;
  const recovery=props.io?.recovery || localRecovery;
  const {acknowledge,bufferEdit,recoveries,resolveBufferedRequest,removeDeletedRecovery,announceDeleted}=recovery;
  const request=props.io?.request || localRequest;
  const legacyKey=(id:string)=>`${props.io?.legacyNamespace||''}${account.id}/${id}`;
  const path = accountPath(account.id);
  const contextId = detail?.requested_chat_id || detail?.chat.id || null;
  const contextAddress = detail?.legacy_contexts?.find(c => c.chat_id === contextId)?.address || detail?.chat.participants[0];
  const [draftOptions, setDraftOptions] = useState<DraftSummary[]>([]);
  const [draftChoice, setDraftChoice] = useState<string | null>(props.draftId || null);
  const [content, setContent] = useState<DraftContent>(() => props.initial || { ...blankDraft(contextAddress, contextId, detail?.selection_conflict ? null : detail?.active_thread_id), subject: detail?.selection_conflict ? '' : detail?.threads.find(t => t.id === detail.active_thread_id)?.subject || '', selection_revision: detail?.selection_revision ?? null });
  const [draft, setDraft] = useState<Draft | null>(null);
  const [ready, setReady] = useState(false);
  const [working, setWorking] = useState(false);
  const [activity, setActivity] = useState<'send'|'check'|'delete'>('send');
  const [savedLabel, setSavedLabel] = useState('Загружаем черновик…');
  const [notice, setNotice] = useState('');
  const [warning, setWarning] = useState('');
  const [conflict, setConflict] = useState(false);
  const [local, setLocal] = useState<RecoveryRecord[]>([]);
  const [diagnostics, setDiagnostics] = useState<object | null>(null);
  const [foreignPending, setForeignPending] = useState<RecoveryRecord[]>([]);
  const legacyContext = useRef<string | null>(null);
  const [requestId, setRequestId] = useState<string | null>(null);
  const [canResume, setCanResume] = useState(false);
  const [initialEditor] = useState<Editor>(() => ({ id: props.draftId || crypto.randomUUID(), revision: 0, content,
    seq: 0, saved: 0, writer: crypto.randomUUID() }));
  const editor = useRef(initialEditor);
  const completedMessage=useRef<string|null>(null);
  const alive = useRef(true);
  const generation = useRef(0);
  const deletingToken = useRef<string | null>(null);
  const deletedIds = useRef(new Set<string>());
  const locked = useRef(false);
  const blocked = useRef(false);
  const guard = useRef(false);
  const legacy = useRef<PendingSend | null>(null);
  const restored = useRef<RecoveryRecord | null>(null);
  const chain = useRef<Promise<unknown>>(Promise.resolve());
  const choiceChain = useRef<Promise<unknown>>(Promise.resolve());
  const writeChain = useRef<Promise<unknown>>(Promise.resolve());
  const latestBuffer = useRef<RecoveryRecord | null>(null);
  const writingBuffer = useRef(false);
  async function draftRequest<T>(auth: string, url: string, options: RequestInit = {}): Promise<T> {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 45000);
    try { return await request<T>(auth, url, { ...options, signal: options.signal || controller.signal }); }
    finally { clearTimeout(timer); }
  }
  function record(): RecoveryRecord {
    const e = editor.current;
    return { key: `${account.id}/${e.id}/${e.writer}`, account: account.id, draft: e.id,
      writer: e.writer, sequence: e.seq, revision: e.revision, content: { ...e.content },
      updated: Date.now(), ...(e.attempt ? { request: e.attempt } : {}) };
  }
  function buffer() {
    latestBuffer.current = record();
    if (!writingBuffer.current) {
      writingBuffer.current = true;
      writeChain.current = (async () => {
        try {
          while (latestBuffer.current) {
            const value = latestBuffer.current;
            latestBuffer.current = null;
            await bufferEdit(value);
            if (alive.current && editor.current.seq === value.sequence && editor.current.saved < value.sequence) {
              setSavedLabel(props.io?.web&&props.io.localEdits&&!props.io.localEdits()&&!value.request?'Сохранение…':'Последние изменения сохранены локально; ожидают подтверждения приложения');
            }
          }
        } finally { writingBuffer.current = false; }
      })();
      void writeChain.current.catch(() => { if (alive.current) setWarning('Локальное восстановление недоступно. Не закрывайте страницу до сохранения черновика в приложении.'); });
    }
    return writeChain.current;
  }
  function change(update: Partial<DraftContent>) {
    if (guard.current || locked.current || !ready || conflict || local.length) return;
    const e = editor.current;
    e.content = { ...e.content, ...update }; e.seq += 1;
    setContent(e.content); setSavedLabel('Сохранение…');
    if (update.mode !== undefined || update.compose_thread_id !== undefined) void saveChoice(e.content);
    if (e.revision || hasUserContent(e.content)) void buffer();
    else {
      e.saved = e.seq; setSavedLabel(''); // Selection-only change is not a draft autosave.
      const sequence = e.seq;
      void writeChain.current.catch(() => undefined).then(async () => {
        if (editor.current !== e || e.seq !== sequence) return;
        for (const row of await recoveries(account.id,e.id)) if (row.writer === e.writer && !row.request) await acknowledge(row);
      }).catch(() => undefined);
    }
  }
  function apply(value: Draft) {
    setDraft(value); setRequestId(value.active_request);
    locked.current = isLocked(value);
    if (value.send?.status === 'failed') setNotice(failure(value.send));
    else if (value.send?.status === 'accepted') setNotice('Отправлено');
    else if (value.send) setNotice(UNKNOWN_MESSAGE);
  }
  useEffect(() => {
    alive.current = true;
    let cancelled = false;
    const epoch = generation.current;
    async function load() {
      try {
        let id = draftChoice || props.draftId;
        if (id && deletedIds.current.has(id)) id = undefined;
        if (detail) {
          const list = await draftRequest<{ drafts: DraftSummary[] }>(token, `${path}/drafts?chat_id=${encodeURIComponent(detail.chat.id)}`);
          if (cancelled || epoch !== generation.current || !alive.current) return;
          setDraftOptions(list.drafts);
          if (!id && list.drafts.length > 1) {
            blocked.current = true; setNotice('У контакта несколько сохранённых черновиков. Выберите нужный.'); return;
          }
          id = id || list.drafts[0]?.draft_id;
        }
        let value: Draft | null = null;
        if (id) {
          try { value = await draftRequest<Draft>(token, `${path}/drafts/${id}`); }
          catch (error) { if (!(error instanceof ApiError && error.status === 404)) throw error; }
        }
        if (cancelled || epoch !== generation.current || !alive.current) return;
        if (value) {
          Object.assign(editor.current, { id: value.draft_id, revision: value.revision, content: value.content, seq: 0, saved: 0, pending: undefined, attempt: undefined });
          blocked.current = false;
          setContent(value.content); apply(value); setSavedLabel('Черновик сохранён');
        } else setSavedLabel('Новый черновик');
        let rows: RecoveryRecord[] = [];
        try {
          const accountRows = await recoveries(account.id);
          rows = accountRows.filter(row => row.draft === editor.current.id);
          if(value){const remaining:RecoveryRecord[]=[];for(const row of rows){const keys=[...new Set([...Object.keys(row.content),...Object.keys(value.content)])] as (keyof DraftContent)[];if(!row.request&&row.revision<=value.revision&&keys.every(key=>JSON.stringify(row.content[key])===JSON.stringify(value!.content[key])))await acknowledge(row);else remaining.push(row);}rows=remaining;}
          // Conservative account-local gate: a lost POST may not yet be in
          // Outbox. Never bypass its buffered UUID through another alias/draft.
          setForeignPending(accountRows.filter(row => row.request && row.draft !== editor.current.id));
        }
        catch { setWarning('Локальное восстановление недоступно. Не закрывайте страницу до подтверждения сохранения.'); }
        if (cancelled || epoch !== generation.current || !alive.current) return;
        if (rows.length) { setLocal(rows); blocked.current = true; setNotice('Найдены локальные изменения. Выберите вариант восстановления.'); }
        if (detail && !props.io?.web) {
          try {
            for (const id of detail.chat.legacy_chat_ids || [contextId!]) {
              const prior = readPending(legacyKey(id));
              if (prior) {
                legacyContext.current = id; legacy.current = prior; locked.current = true; blocked.current = true;
                setRequestId(prior.request_id); setNotice('Сохранилась предыдущая попытка отправки. Сначала проверьте её результат.'); break;
              }
            }
          } catch { locked.current = true; blocked.current = true; setNotice('Не удалось прочитать предыдущую попытку. Повторная отправка заблокирована до проверки.'); }
        }
      } catch (error) {
        if (cancelled || epoch !== generation.current || !alive.current) return;
        setNotice(errorText(error));
        try {
          const rows = await recoveries(account.id, props.draftId);
          if (cancelled || epoch !== generation.current || !alive.current) return;
          if (detail) setLocal(rows.filter(row => detail.chat.legacy_chat_ids?.includes(row.content.chat_id || '') || row.content.chat_id === contextId));
          else setLocal(rows);
          blocked.current = true;
        } catch { if (!cancelled && epoch === generation.current && alive.current) setWarning('Локальное восстановление недоступно. Сохранность ввода до подтверждения приложения не гарантируется.'); }
      } finally { if (!cancelled && epoch === generation.current && alive.current) setReady(true); }
    }
    void load();
    return () => { cancelled = true; alive.current = false; };
  }, [draftChoice]); // A keyed composer owns exactly one account/context for its lifetime.

  useEffect(() => {
    if (!ready || !props.reply || locked.current) return;
    change({ mode: 'reply', topic_chosen:true, recipient_text: destination(props.reply), compose_thread_id: props.reply.thread_id, reply_message_id: props.reply.id,
      subject: props.reply.subject, selection_revision: contextRevision() });
  }, [props.reply, ready]);

  useEffect(()=>{
    const e=editor.current,accepted=completedMessage.current?detail?.messages.find(row=>row.message_id===completedMessage.current):undefined;
    const thread=accepted?detail?.threads.find(row=>row.id===accepted.thread_id):undefined;
    if(!ready||locked.current||e.revision||e.seq||e.content.body||e.content.mode!=='new'||e.content.topic_chosen!==false||!thread)return;
    e.content={...e.content,mode:'continue',topic_chosen:true,compose_thread_id:thread.id,reply_message_id:null,subject:thread.subject,selection_revision:contextRevision()};
    completedMessage.current=null;setContent(e.content);
  },[detail,ready,content]);

  function contextRevision(): number | null {
    return detail?.legacy_contexts?.find(c => c.chat_id === editor.current.content.chat_id)?.selection_revision ?? detail?.selection_revision ?? null;
  }
  function destination(message?: Message): string {
    if (!message) return editor.current.content.recipient_text;
    if (message.reply_destination) return message.reply_destination;
    if (message.direction === 'incoming') {
      // The backend is authoritative for Reply-To validation. Preserve From;
      // do not infer ownership or a different destination from arbitrary headers.
      return message.from.email;
    }
    return message.to.find(a => (detail?.chat.addresses || detail?.chat.participants || []).includes(a.email))?.email || editor.current.content.recipient_text;
  }
  async function chooseDraft(id: string) {
    if (guard.current || working) return;
    if (editor.current.seq !== editor.current.saved) {
      try { await saveLatest(); } catch (error) { setNotice(errorText(error)); return; }
    }
    setReady(false); setDraftChoice(id);
  }
  async function saveLatest(): Promise<Draft> {
    const run = async () => {
      await choiceChain.current.catch(() => undefined);
      const e = editor.current;
      const epoch = generation.current;
      const current = () => epoch === generation.current && editor.current === e;
      if (!e.revision && !hasUserContent(e.content)) throw new ApiError('Нет содержимого черновика.', 422, undefined, 'empty_draft');
      let result: Draft | null = null;
      if (e.revision && e.saved === e.seq && !e.pending) {
        result = await draftRequest<Draft>(token, `${path}/drafts/${e.id}`);
        if (!current()) throw new ApiError('Черновик удалён.', 410, undefined, 'draft_deleted');
        if (result.revision !== e.revision) throw new ApiError('Черновик изменён в другой вкладке.', 409, undefined, 'draft_revision_conflict');
        if (alive.current) apply(result);
        return result;
      }
      do {
        if (!e.pending) e.pending = { seq: e.seq, mutation: crypto.randomUUID(), expected: e.revision, content: { ...e.content } };
        const pending = e.pending;
        const savedRecord = { ...record(), sequence: pending.seq };
        result = await draftRequest<Draft>(token, `${path}/drafts/${e.id}`, { method: 'PUT', body: JSON.stringify({
          expected_revision: pending.expected, mutation_id: pending.mutation, content: pending.content,
        }) });
        if (!current()) throw new ApiError('Черновик удалён.', 410, undefined, 'draft_deleted');
        e.revision = result.revision; e.saved = pending.seq; e.pending = undefined;
        if (restored.current && !restored.current.request) {
          await acknowledge(restored.current).catch(() => undefined); restored.current = null;
        }
        if (e.seq === pending.seq) {
          await writeChain.current.catch(() => undefined);
          await acknowledge(savedRecord).catch(() => undefined);
        } else void buffer();
      } while (e.saved !== e.seq);
      if (alive.current) { apply(result); setSavedLabel('Черновик сохранён'); }
      return result;
    };
    const task = chain.current.catch(() => undefined).then(run);
    chain.current = task;
    return task;
  }
  useEffect(() => {
    if (!ready || locked.current || blocked.current || editor.current.seq === editor.current.saved) return;
    const timer = setTimeout(() => { void autosave(); }, 600);
    return () => clearTimeout(timer);
  }, [content, ready]);
  async function autosave() {
    if (!alive.current || locked.current || blocked.current || guard.current) return;
    const epoch = generation.current;
    if (!editor.current.revision && !hasUserContent(editor.current.content)) return;
    try { if (editor.current.revision && !hasUserContent(editor.current.content) && !editor.current.attempt && !draft?.send) await discard(true); else await saveLatest(); }
    catch (error) {
      if (epoch !== generation.current) return;
      blocked.current = true;
      if (alive.current) {
        setSavedLabel('Последние изменения не подтверждены приложением'); setNotice(errorText(error));
        if (error instanceof ApiError && [409,410].includes(error.status)) setConflict(true);
      }
    }
  }
  useEffect(() => {
    const timer = setInterval(() => { if (editor.current.seq !== editor.current.saved || (editor.current.revision && !hasUserContent(editor.current.content) && !draft?.send && !editor.current.attempt)) void autosave(); }, 3000);
    const warn = (event: BeforeUnloadEvent) => { if (editor.current.seq !== editor.current.saved) { event.preventDefault(); event.returnValue = ''; } };
    window.addEventListener('beforeunload', warn);
    return () => { clearInterval(timer); window.removeEventListener('beforeunload', warn); };
  }, []);

  useEffect(() => {
    const flush = (event: Event) => {
      const waitUntil = (event as CustomEvent<{waitUntil(task:Promise<unknown>):void}>).detail?.waitUntil;
      if (!waitUntil || !ready || editor.current.seq === editor.current.saved) return;
      waitUntil((async () => {
        await buffer();
        if (guard.current || locked.current || blocked.current) throw new Error('Неподтверждённый черновик');
        await saveLatest();
      })());
    };
    window.addEventListener('email-messenger-flush-editors', flush);
    return () => window.removeEventListener('email-messenger-flush-editors', flush);
  }, [ready]);

  async function check() {
    if (guard.current) return;
    setActivity('check'); guard.current = true; setWorking(true);
    try {
      if (legacy.current && detail) {
        const prior = legacy.current;
        const result = await draftRequest<SendResponse>(token, `${path}/sends/${prior.request_id}`);
        if (result.send.status === 'accepted' || result.send.status === 'failed') {
          const cleared = await comparePending(legacyKey(legacyContext.current || contextId || ''), null, prior.request_id);
          if (!cleared.applied && cleared.pending) { setNotice(UNKNOWN_MESSAGE); return; }
          const next = (detail.chat.legacy_chat_ids || [contextId!]).map(id => ({ id, pending: readPending(legacyKey(id)) })).find(row => row.pending);
          if (next?.pending) { legacy.current = next.pending; legacyContext.current = next.id; setRequestId(next.pending.request_id); setNotice(UNKNOWN_MESSAGE); return; }
          legacy.current = null; locked.current = false; blocked.current = false;
          setRequestId(null); setNotice(result.send.status === 'accepted' ? 'Предыдущее письмо отправлено. Новую отправку можно подготовить отдельно.' : 'Предыдущая попытка завершилась без отправки.');
        } else setNotice(UNKNOWN_MESSAGE);
        return;
      }
      const value = await draftRequest<Draft>(token, `${path}/drafts/${editor.current.id}`);
      if (!alive.current) return;
      if (editor.current.attempt && value.active_request && value.active_request !== editor.current.attempt && value.send?.status !== 'failed') {
        locked.current = true; setConflict(true); setRequestId(value.active_request);
        setNotice('Черновик связан с другой попыткой. Откройте версию приложения и проверьте её результат.'); return;
      }
      const id = editor.current.attempt || value.active_request;
      if (!editor.current.attempt || value.active_request === editor.current.attempt) apply(value);
      else { locked.current = true; setRequestId(editor.current.attempt); }
      if (id) {
        const result = await draftRequest<SendResponse>(token, `${path}/sends/${id}`);
        if (!alive.current) return;
        if (result.send.status === 'accepted') {
          await resolveBufferedRequest(restored.current || record()).catch(() => undefined);
          restored.current = null;
          locked.current = true; setNotice('Отправлено'); props.onAccepted(result.send);
          if(detail){
            const confirmed=await draftRequest<Draft>(token,`${path}/drafts/${editor.current.id}`);
            if(alive.current&&confirmed.completed===1&&confirmed.send?.status==='accepted'&&confirmed.active_request===id){
              const wasNew=editor.current.content.mode==='new';resetEditor([confirmed.draft_id]);completedMessage.current=wasNew?result.send.message_id:null;setNotice('Письмо принято почтовым сервером.');
            }
          }
        } else if (result.send.status === 'failed') {
          await resolveBufferedRequest(restored.current || record()).catch(() => undefined);
          restored.current = null;
          editor.current.attempt = undefined; locked.current = false; setNotice(failure(result.send));
        } else { locked.current = true; setNotice(UNKNOWN_MESSAGE); }
      }
    } catch (error) { if (alive.current) { locked.current = true; setNotice(UNKNOWN_MESSAGE); setCanResume(!legacy.current && error instanceof ApiError && error.status === 404 && !!editor.current.attempt); } }
    finally { guard.current = false; if (alive.current) setWorking(false); }
  }
  async function resume() {
    if (!editor.current.attempt || !canResume || guard.current) return;
    guard.current = true; setWorking(true);
    try {
      await draftRequest(token, `${path}/drafts/${editor.current.id}/send`, { method: 'POST', body: JSON.stringify({ source_revision: editor.current.revision, request_id: editor.current.attempt, ...(draft?.active_request ? { retry_of_request_id: draft.active_request } : {}) }) });
      setCanResume(false);
    } catch { setNotice(UNKNOWN_MESSAGE); }
    finally { guard.current = false; setWorking(false); void check(); }
  }
  async function send() {
    const current=editor.current.content;
    if (guard.current || locked.current || blocked.current || foreignPending.length || !ready || !props.session?.sending_enabled || !account.credential_available || !current.body.trim() || !current.recipient_text.trim() || (current.mode!=='new'&&!current.compose_thread_id) || (detail&&current.mode==='new'&&current.topic_chosen===false)) return;
    if(props.session?.real_send_confirmation&&!window.confirm(`Это настоящая отправка письма. Получатель: ${current.recipient_text}. Продолжить?`))return;
    setActivity('send'); guard.current = true; setWorking(true); setNotice('');
    let issued = false;
    try {
      const saved = await saveLatest(); // durable ACK of exact current version, including debounce
      if (saved.send && saved.send.status !== 'failed') { apply(saved); return; }
      const e = editor.current;
      e.attempt = crypto.randomUUID(); setRequestId(e.attempt);
      if(props.io?.web) await buffer(); else await buffer().catch(() => undefined); // Web UUID must survive reload before POST.
      locked.current = true; issued = true;
      const controller = new AbortController();
      const deadline = setTimeout(() => controller.abort(), 45000);
      let result: SendResponse;
      try {
        result = await draftRequest<SendResponse>(token, `${path}/drafts/${e.id}/send`, { method: 'POST', signal: controller.signal,
          body: JSON.stringify({ source_revision: saved.revision, request_id: e.attempt,
            ...(saved.active_request ? { retry_of_request_id: saved.active_request } : {}) }) });
      } finally { clearTimeout(deadline); }
      if (result.send.status === 'accepted' || result.send.status === 'failed') {
        await resolveBufferedRequest(restored.current || record()).catch(() => undefined);
          restored.current = null;
      }
      if (!alive.current) return;
      if (result.send.status === 'accepted') {
        setNotice('Отправлено'); props.onAccepted(result.send);
      } else if (result.send.status === 'failed') {
        e.attempt = undefined; locked.current = false; setNotice(failure(result.send));
      } else setNotice(UNKNOWN_MESSAGE);
      const fresh = await draftRequest<Draft>(token, `${path}/drafts/${e.id}`);
      if (alive.current && editor.current===e) {
        if(detail&&fresh.completed===1&&fresh.send?.status==='accepted'&&fresh.active_request===e.attempt){
          resetEditor([fresh.draft_id]);completedMessage.current=e.content.mode==='new'?result.send.message_id:null;setNotice('Письмо принято почтовым сервером.');
        }else apply(fresh);
      }
    } catch (error) {
      if (!alive.current) return;
      if (issued) {
        // Explicit validation/permission refusal occurs before submission. Conflicts may refer to another active send.
        if (!props.io?.web && error instanceof ApiError && [403, 422].includes(error.status)) {
          locked.current = false;
          await resolveBufferedRequest(restored.current || record()).catch(() => undefined);
          restored.current = null;
          editor.current.attempt = undefined; setRequestId(null); setNotice(errorText(error));
        } else { locked.current = true; setNotice(UNKNOWN_MESSAGE); }
      } else { blocked.current = true; if (error instanceof ApiError && error.status === 409) { setConflict(true); setNotice(errorText(error)); } else setNotice('Не удалось сохранить черновик. Письмо не отправлялось.'); }
    } finally { guard.current = false; if (alive.current) setWorking(false); }
  }
  async function restore(row: RecoveryRecord) {
    if (guard.current) return;
    const e = editor.current;
    restored.current = row;
    // Never overwrite a newer SQLite version. Request recovery is read-only until checked.
    if (row.request) {
      Object.assign(e, { id: row.draft, revision: row.revision, content: row.content, attempt: row.request });
      setContent(row.content); setRequestId(row.request); locked.current = true;
      blocked.current = true; setNotice(UNKNOWN_MESSAGE); setLocal([]); return;
    }
    if (local.some(candidate => candidate.request)) { setNotice(UNKNOWN_MESSAGE); return; }
    if (draft?.send && draft.send.status !== 'failed') { setNotice('Сначала проверьте исходную отправку.'); return; }
    if (e.revision !== row.revision) { e.content = row.content; setContent(row.content); setConflict(true); setNotice('Локальная версия отличается от версии приложения. Сохраните отдельную копию.'); return; }
    if (!draft) e.id = row.draft;
    e.content = row.content; e.seq += 1; setContent(e.content); setLocal([]); blocked.current = false;
    void buffer();
    // Explicit restore is the user's consent to save this version with CAS.
  }
  async function copyTo(nextAccount: string, value: DraftContent, recoveryCopy = false) {
    if (locked.current || guard.current || editor.current.attempt || local.some(row => row.request)) { setNotice(UNKNOWN_MESSAGE); return; }
    try {
      // Normal account changes must preserve the source before navigation.
      // An explicit conflict copy preserves its already-acknowledged IDB record.
      if (!recoveryCopy) await saveLatest();
      props.onCopy(nextAccount, { ...value, chat_id: null, mode: 'new', compose_thread_id: null, reply_message_id: null, selection_revision: null });
    } catch (error) { setNotice(errorText(error)); }
  }
  async function serverVersion() {
    if (editor.current.attempt || legacy.current || local.some(row => row.request)) { setNotice(UNKNOWN_MESSAGE); return; }
    try {
      const fresh = await draftRequest<Draft>(token, `${path}/drafts/${editor.current.id}`);
      if (!alive.current) return;
      if (!window.confirm('Отложить локальные изменения и открыть сохранённую версию? Локальная копия останется доступной для восстановления.')) return;
      Object.assign(editor.current, { content: fresh.content, revision: fresh.revision, saved: editor.current.seq, pending: undefined, attempt: fresh.send?.status === 'failed' ? undefined : fresh.active_request || undefined });
      setContent(fresh.content); apply(fresh); blocked.current = false; setConflict(false); setLocal([]); setSavedLabel('Черновик сохранён');
    } catch (error) { setNotice(errorText(error)); }
  }
  async function inspect() {
    if (!requestId) return;
    try { setDiagnostics(await draftRequest(token, `${path}/sends/${requestId}/diagnostics`)); }
    catch (error) { setNotice(errorText(error)); }
  }
  async function saveChoice(value: DraftContent) {
    if (!detail || !value.chat_id) return;
    const epoch = generation.current;
    try {
      const source = editor.current;
      const task = choiceChain.current.catch(() => undefined).then(async () => {
        if (epoch !== generation.current) return;
        const result = await draftRequest<{selection_revision:number}>(token, `${path}/chats/${value.chat_id}/active-thread`, { method: 'PUT', body: JSON.stringify({ thread_id: value.mode === 'new' ? null : value.compose_thread_id }) });
        if (editor.current === source && epoch === generation.current && source.content.chat_id===value.chat_id && source.content.compose_thread_id===value.compose_thread_id && source.content.mode===value.mode && source.content.reply_message_id===value.reply_message_id) source.content = { ...source.content, selection_revision:result.selection_revision };
      });
      choiceChain.current = task;
      await task;
    } catch (error) { if (alive.current && epoch === generation.current) setNotice(errorText(error)); }
  }
  function resetDeleted(ids: string[]) {
    ids.forEach(id => deletedIds.current.add(id));
    resetEditor(ids);
  }
  function resetEditor(ids: string[]) {
    completedMessage.current=null;generation.current++;
    const source = editor.current.content;
    const thread = detail ? source.mode === 'new' ? null : source.compose_thread_id : null;
    const fresh = { ...blankDraft(detail ? source.recipient_text : '', detail ? source.chat_id || contextId : null, thread),
      subject: thread ? detail?.threads.find(t => t.id === thread)?.subject || source.subject : '', selection_revision: detail ? contextRevision() : null };
    editor.current = { id: crypto.randomUUID(), writer: crypto.randomUUID(), content: fresh, revision: 0, seq: 0, saved: 0 };
    latestBuffer.current = null; chain.current = Promise.resolve(); restored.current = null;
    locked.current = false; blocked.current = false; guard.current = false; deletingToken.current = null;
    setContent(fresh); setDraft(null); setRequestId(null); setCanResume(false); setConflict(false); setLocal([]); setDiagnostics(null);
    setDraftOptions(rows => rows.filter(row => !ids.includes(row.draft_id)));
    setNotice(''); setSavedLabel(''); setWorking(false); setReady(true);
  }
  async function discard(automatic=false) {
    if (guard.current || locked.current) return;
    const found:RecoveryRecord[] = await recoveries(account.id,editor.current.id).catch(() => []);
    if(automatic&&found.some(row=>row.request)){blocked.current=true;setNotice('Есть непроверенная отправка этого черновика. Автоматическое удаление остановлено.');return;}
    const confirmed:RecoveryRecord[]=automatic?found.filter(row=>row.writer===editor.current.writer):found;
    if (!alive.current || guard.current || locked.current) return;
    confirmed.push(record());
    const dirty = editor.current.seq !== editor.current.saved || confirmed.some(row => row.sequence > 0);
    if (automatic && (hasUserContent(editor.current.content) || editor.current.attempt || draft?.send)) return;
    if (!automatic && !window.confirm(dirty ? 'Удалить черновик вместе с несохранёнными изменениями?' : 'Удалить этот черновик?')) return;
    setActivity('delete'); guard.current = true; setWorking(true);
    const source = editor.current;
    try {
      await chain.current.catch(() => undefined);
      await writeChain.current.catch(() => undefined);
      const result = await draftRequest<{ deleted: {draft_id:string;expected_revision:number}[] }>(token, `${path}/drafts/${source.id}?expected_revision=${source.revision}`, { method:'DELETE' });
      const ids = result.deleted.map(item => item.draft_id);
      try { await removeDeletedRecovery(account.id,result.deleted,confirmed); }
      catch { setWarning('Черновик удалён в приложении, но очистку локального восстановления подтвердить не удалось.'); }
      if (alive.current) { resetDeleted(ids); if(automatic){editor.current.content={...source.content};setContent(editor.current.content);} }
      announceDeleted(account.id,result.deleted,crypto.randomUUID());
    } catch (error) { if (alive.current) {setNotice(errorText(error));if(automatic){blocked.current=true;if(error instanceof ApiError&&[409,410].includes(error.status))setConflict(true);}} }
    finally { guard.current = false; if (alive.current) setWorking(false); }
  }
  useEffect(() => {
    const inspectEditor = (event: Event) => {
      const data = (event as CustomEvent).detail;
      if (data.account !== account.id) return;
      const snapshot = record();
      data.buffers.push({key:snapshot.key,sequence:snapshot.sequence});
      if (guard.current || locked.current || editor.current.attempt || legacy.current) data.protected.push(editor.current.id);
      if (!editor.current.revision && hasUserContent(editor.current.content) && !editor.current.attempt) data.local.push({ draft_id:editor.current.id, expected_revision:0 });
      if (editor.current.seq !== editor.current.saved) data.dirty = true;
    };
    const freeze = (event: Event) => {
      const data = (event as CustomEvent).detail;
      if (data.account === account.id && data.items.some((item:{draft_id:string}) => item.draft_id === editor.current.id)) {
        deletingToken.current = data.token; setActivity('delete'); guard.current = true; setWorking(true);
      }
    };
    const unfreeze = (event: Event) => { if ((event as CustomEvent).detail.token === deletingToken.current) { deletingToken.current = null; guard.current = false; setWorking(false); } };
    const removed = (data: {account:string;items:{draft_id:string;expected_revision:number}[];token:string}) => {
      if (data.account !== account.id) return;
      const ids = data.items.map(item => item.draft_id);
      void removeDeletedRecovery(account.id,data.items).catch(() => setWarning('Не удалось подтвердить очистку локальной копии.'));
      if (!ids.includes(editor.current.id)) { setDraftOptions(rows => rows.filter(row => !ids.includes(row.draft_id))); return; }
      if (deletingToken.current === data.token || editor.current.seq === editor.current.saved) resetDeleted(ids);
      else { generation.current++; deletedIds.current.add(editor.current.id); blocked.current = true; setConflict(true); setNotice('Черновик удалён в другой вкладке. Ваш текст сохранён в редакторе; сохраните отдельную копию.'); }
    };
    const listener = (event: Event) => removed((event as CustomEvent).detail);
    window.addEventListener(recovery.events.inspect,inspectEditor); window.addEventListener(recovery.events.freeze,freeze); window.addEventListener(recovery.events.unfreeze,unfreeze); window.addEventListener(recovery.events.deleted,listener);
    const channel = typeof BroadcastChannel !== 'undefined' ? new BroadcastChannel(recovery.channel) : null;
    if (channel) channel.onmessage = event => removed(event.data);
    return () => { window.removeEventListener(recovery.events.inspect,inspectEditor); window.removeEventListener(recovery.events.freeze,freeze); window.removeEventListener(recovery.events.unfreeze,unfreeze); window.removeEventListener(recovery.events.deleted,listener); channel?.close(); };
  }, []);
  useEffect(()=>{
    const node=bodyInput.current;if(!node)return;
    const resize=()=>{node.style.height='0px';node.style.height=`${Math.max(30,Math.min(144,window.innerHeight*.22,node.scrollHeight))}px`;};
    resize();window.addEventListener('resize',resize);
    return()=>window.removeEventListener('resize',resize);
  },[content.body,ready,draftChoice]);
  const readonly = !ready || working || locked.current || !!local.length || conflict;
  const historyProblem = draft?.send?.status === 'accepted' && (['failed', 'uncertain'].includes(draft.send.sent_persistence || '') || draft.send.sent_job_state === 'waiting_credentials');
  if (draftOptions.length > 1 && !draftChoice && !draft) return <section className="durable-composer"><h3>Выберите черновик</h3><p>Адреса контакта объединены автоматически. Черновики сохранены отдельно.</p>{draftOptions.map(row => <button key={row.draft_id} onClick={() => void chooseDraft(row.draft_id)}>{row.subject || 'Без темы'} · {row.recipient}</button>)}</section>;
  return <section className="durable-composer" aria-busy={!ready || working} data-draft-id={editor.current.id} data-draft-revision={editor.current.revision} data-draft-state={!ready ? 'loading' : editor.current.seq === editor.current.saved ? editor.current.revision ? 'saved' : 'empty' : 'dirty'} aria-label={detail ? 'Сообщение' : 'Новая переписка'}>
    {(draftOptions.length > 1 || draftOptions.some(row => row.draft_id !== editor.current.id)) && <label>Черновик<select aria-label="Черновик контакта" disabled={working} value={draftOptions.some(row => row.draft_id === editor.current.id) ? editor.current.id : ''} onChange={e => void chooseDraft(e.target.value)}><option value="" disabled>Новое сообщение</option>{draftOptions.map(row => <option key={row.draft_id} value={row.draft_id}>{row.subject || 'Без темы'} · {row.recipient}</option>)}</select></label>}
    {!detail && <h2>Новая переписка</h2>}
    <div className="compose-module"><div className="composer-meta"><div className="composer-context"><span>От: {account.email}{props.session?.real_mail?' · Настоящее письмо':''}</span><span className="keyboard-hint">Ctrl / ⌘ + Enter</span></div>
    <div className="draft-fields">{!detail && <><label>От аккаунта<select aria-label="Аккаунт отправителя" value={account.id} disabled={!ready || working || locked.current} onChange={event => {
      if (window.confirm('Создать отдельную копию черновика для другого аккаунта? Исходник сохранится.')) void copyTo(event.target.value, content);
    }}>{props.accounts.map(a => <option key={a.id} value={a.id}>{a.email}</option>)}</select></label>
      <label>Кому<input aria-label="Получатель" value={content.recipient_text} readOnly={!!detail || readonly} maxLength={320} onChange={e => change({ recipient_text: e.target.value })} /></label></>}
      {detail && <label className="active-topic"><span className="sr-only">Тема переписки</span><select aria-label="Тема переписки" value={content.mode === 'new' ? content.topic_chosen === false ? '' : '__new__' : content.compose_thread_id || ''} disabled={readonly} onChange={e => {
        const thread = detail.threads.find(t => t.id === e.target.value);
        const target = thread ? detail.messages.filter(m => m.thread_id === thread.id && m.message_id).at(-1) : undefined;
        change({ mode: thread ? 'continue' : 'new', topic_chosen:true, recipient_text: destination(target), compose_thread_id: thread?.id || null,
          reply_message_id: null, subject: thread?.subject || '', selection_revision: contextRevision() });
      }}><option value="">Выберите тему</option>{detail.threads.map(thread => <option key={thread.id} value={thread.id}>{thread.subject || 'Без темы'}{detail.threads.filter(t=>(t.subject||'')===(thread.subject||'')).length>1?` (${detail.threads.filter(t=>(t.subject||'')===(thread.subject||'')).findIndex(t=>t.id===thread.id)+1})`:''}</option>)}<option value="__new__">Новая тема</option></select></label>}
      {detail && content.mode === 'new' && content.topic_chosen !== false && (detail.chat.addresses?.length || 0) > 1 && <label>Адрес нового письма<select aria-label="Адрес нового письма" disabled={readonly} value={content.recipient_text} onChange={e => change({ recipient_text: e.target.value })}>{detail.chat.addresses!.map(raw => <option key={raw} value={raw}>{raw}</option>)}</select></label>}
      {(!detail || content.mode === 'new' && content.topic_chosen !== false) && <label>{detail ? 'Заголовок новой темы' : 'Тема'}<input aria-label="Тема письма" value={content.subject} readOnly={readonly || content.mode !== 'new'} maxLength={200} onChange={e => change({ subject: e.target.value })} /></label>}
      {content.mode === 'reply' && <><small>Ответ на выбранное письмо</small><button disabled={readonly} onClick={() => change({ mode: 'continue', reply_message_id: null })}>Снять выбор письма для ответа</button></>}
    </div>
    {detail && content.mode !== 'new' && (detail.chat.addresses?.length || 0) > 1 && <small className="compose-destination" aria-label="Адрес ответа">Ответ: {content.recipient_text}</small>}
    <div className="composer-toolbar"><small role="status" aria-label="Состояние черновика" title={savedLabel}>{savedLabel==='Черновик сохранён'?'Сохранено':savedLabel==='Новый черновик'?'':savedLabel}</small><div className="composer-toolbar-actions">{!readonly && (editor.current.revision > 0 || hasUserContent(content)) && (!draft?.send || draft.send.status === 'failed') && <Menu label="Меню черновика"><button role="menuitem" onClick={() => void discard()}>Удалить черновик</button></Menu>}</div></div>
    </div><div className="composer"><textarea ref={bodyInput} aria-label="Черновик сообщения" placeholder="Сообщение…" maxLength={100000} rows={1} value={content.body} readOnly={readonly} onChange={e => change({ body: e.target.value })} onKeyDown={e => { if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') { e.preventDefault(); void send(); } }} /><button className="send-button" title="Отправить · Ctrl / ⌘ + Enter" aria-label={working ? activity === 'delete' ? 'Удаление черновика' : activity === 'check' ? 'Проверка результата' : 'Отправляется' : 'Отправить сообщение'} aria-busy={working} disabled={!ready || readonly || blocked.current || !!foreignPending.length || !props.session?.sending_enabled || !account.credential_available || !content.body.trim() || !content.recipient_text.trim() || (content.mode !== 'new' && !content.compose_thread_id) || (!!detail && content.mode === 'new' && content.topic_chosen === false)} onClick={() => void send()}>{working ? <span className="send-spinner" /> : <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d="M12 19V5m-6 6 6-6 6 6"/></svg>}</button></div>
    </div><span className="sr-only" role="status">{working ? activity === 'delete' ? 'Удаляем черновик…' : activity === 'check' ? 'Проверяем результат…' : 'Отправляется…' : savedLabel === 'Черновик сохранён' ? savedLabel : ''}</span><div className="draft-status">{notice && notice !== 'Отправлено' && <p role="alert">{notice}</p>}{historyProblem && <p>Не удалось подтвердить сохранение истории. Отправлять письмо повторно не нужно.</p>}</div>
    {foreignPending.length > 0 && <p role="alert">Есть другая непроверенная попытка отправки в этом аккаунте. <button disabled={working} onClick={async () => {
      const unresolved: RecoveryRecord[] = [];
      for (const row of foreignPending) {
        try {
          const result = await draftRequest<SendResponse>(token, `${path}/sends/${row.request}`);
          if (result.send.status === 'accepted' || result.send.status === 'failed') await resolveBufferedRequest(row);
          else unresolved.push(row);
        } catch { unresolved.push(row); }
      }
      if (alive.current) setForeignPending(unresolved);
    }}>Проверить сохранённые попытки</button></p>}
    {warning && <p role="alert">{warning}</p>}
    {!props.session?.sending_enabled && <small>Отправка выключена. Черновики можно сохранять.</small>}
    {local.map(row => <div className="recovery-choice" key={row.key}><p>Доступна локальная версия от {new Date(row.updated).toLocaleString('ru-RU')}</p><button onClick={() => void restore(row)}>Восстановить локальные изменения</button>{!row.request && !locked.current && <button onClick={() => void copyTo(account.id, row.content, true)}>Сохранить отдельную копию</button>}</div>)}
    {conflict && !editor.current.attempt && <button onClick={() => void copyTo(account.id, editor.current.content, true)}>Сохранить отдельную копию</button>}
    {(conflict || local.length > 0) && <button onClick={() => void serverVersion()}>Открыть версию приложения</button>}
    {!readonly && blocked.current && !editor.current.attempt && (editor.current.revision > 0 || hasUserContent(content)) && <button className="text-button" onClick={() => { blocked.current = false; void autosave(); }}>Сохранить черновик</button>}
    {canResume && <button disabled={working || !props.session?.sending_enabled} onClick={() => void resume()}>Продолжить исходную попытку с тем же идентификатором</button>}

    {requestId && <><button className="text-button" disabled={working} onClick={() => void check()}>Проверить результат</button><button className="text-button" onClick={() => void inspect()}>Сведения об отправке</button></>}
    {diagnostics && <details open><summary>Диагностика</summary><pre>{JSON.stringify(diagnostics, null, 2)}</pre><button onClick={() => {
      const url = URL.createObjectURL(new Blob([JSON.stringify(diagnostics, null, 2)], { type: 'application/json' }));
      const a = document.createElement('a'); a.href = url; a.download = 'email-messenger-diagnostics.json'; a.click(); setTimeout(() => URL.revokeObjectURL(url), 0);
    }}>Скачать диагностику</button></details>}
  </section>;
}
