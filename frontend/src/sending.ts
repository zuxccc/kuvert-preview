import type { Message, SendRequest, SendRecord, SendStatus, SentPersistenceStatus } from './types';

export interface ComposeIntent {
  chatId: string;
  body: string;
  newTopic: boolean;
  subject: string;
  activeThreadId: string | null;
  selectionRevision?: number;
  reply: Pick<Message, 'id' | 'thread_id'> | null;
}
export interface PendingSend {
  request_id: string;
  fingerprint: string;
  context_fingerprint?: string;
  status: SendStatus | 'unknown';
  retry_same_key?: boolean;
  selection_revision?: number;
}
const PREFIX = 'email-messenger-send:';

export function buildSendRequest(requestId: string, intent: ComposeIntent): SendRequest {
  if (!intent.chatId || !intent.body.trim()) throw new Error('Введите текст сообщения.');
  const base = { request_id: requestId, chat_id: intent.chatId, body: intent.body, ...(intent.selectionRevision !== undefined ? { selection_revision: intent.selectionRevision } : {}) };
  if (intent.newTopic) {
    if (/[\r\n\0]/.test(intent.subject)) throw new Error('Тема должна занимать одну строку.');
    return { ...base, mode: 'new', subject: intent.subject.trim() };
  }
  if (intent.reply) {
    return { ...base, mode: 'reply', thread_id: intent.reply.thread_id, reply_message_id: intent.reply.id };
  }
  if (!intent.activeThreadId) throw new Error('Выберите существующую ветку или создайте новую тему.');
  return { ...base, mode: 'continue', thread_id: intent.activeThreadId };
}
export async function intentFingerprint(payload: SendRequest): Promise<string> {
  const bytes = new TextEncoder().encode(JSON.stringify({ ...payload, request_id: '', selection_revision: undefined }));
  const digest = await crypto.subtle.digest('SHA-256', bytes);
  return Array.from(new Uint8Array(digest), value => value.toString(16).padStart(2, '0')).join('');
}
export async function intentContextFingerprint(payload: SendRequest): Promise<string> {
  return intentFingerprint({ ...payload, body: '' });
}
export function readPending(key: string, storage: Storage = localStorage): PendingSend | null {
  const raw = storage.getItem(PREFIX + key);
  if (!raw) return null;
  try {
    const value = JSON.parse(raw) as PendingSend;
    if (!/^[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}$/i.test(value.request_id) || !/^[\da-f]{64}$/i.test(value.fingerprint) || (value.context_fingerprint !== undefined && !/^[\da-f]{64}$/i.test(value.context_fingerprint))) {
      throw new Error('invalid send record');
    }
    return { request_id: value.request_id, fingerprint: value.fingerprint, context_fingerprint: value.context_fingerprint, status: 'unknown', retry_same_key: value.retry_same_key === true, selection_revision: Number.isSafeInteger(value.selection_revision) && value.selection_revision! >= 0 ? value.selection_revision : undefined };
  } catch { throw new Error('Не удалось восстановить ID отправки. Не отправляйте сообщение повторно до проверки истории.'); }
}
export function savePending(key: string, pending: PendingSend | null, storage: Storage = localStorage): void {
  if (pending) storage.setItem(PREFIX + key, JSON.stringify({ request_id: pending.request_id, fingerprint: pending.fingerprint, context_fingerprint: pending.context_fingerprint, retry_same_key: pending.retry_same_key === true, selection_revision: pending.selection_revision }));
  else storage.removeItem(PREFIX + key);
}
export function accepted(status: SendStatus): boolean { return status === 'accepted'; }
export function draftAfterResult(current: string, submitted: string, status: SendStatus, sameIntent: boolean, ownsCorrelation = true): string {
  return ownsCorrelation && accepted(status) && sameIntent && current === submitted ? '' : current;
}
export function sentStatusLabel(status?: SentPersistenceStatus, reconciled = false, jobState?: string, automaticEnabled = false): string {
  if (status === 'persisted' || reconciled) return 'История сохранена';
  if (status === 'failed') return 'Отправлено · Не удалось подтвердить сохранение истории';
  if (status === 'uncertain') return 'Отправлено · Не удалось подтвердить сохранение истории';
  if (jobState === 'waiting_credentials') return 'Отправлено · Подключите аккаунт для сохранения истории';
  if (automaticEnabled && (jobState === 'pending' || jobState === 'probing')) return 'Отправлено · Сохраняем историю…';
  return 'Отправлено · История пока не подтверждена';
}
export function sendStatusText(status: SendStatus | 'unknown', reconciled = false, persistence?: SentPersistenceStatus): string {
  if (status === 'accepted') {
    if (persistence === 'persisted' || reconciled) return 'Принято SMTP. История сохранена в Отправленных. Доставка и прочтение не подтверждены.';
    if (persistence === 'failed') return 'Принято SMTP. Не удалось сохранить копию в Отправленных. Повторная отправка получателю не требуется.';
    if (persistence === 'uncertain') return 'Принято SMTP. Результат сохранения в Sent неизвестен. Выполняйте только проверку, не повторяйте отправку или APPEND.';
    return 'Принято SMTP. Сохранение истории пока не подтверждено.';
  }
  const labels: Record<SendStatus | 'unknown', string> = {
    accepted: 'Принято SMTP. Подтверждение в Отправленных проверяется обновлением почты.',
    pending: 'Отправка ещё не завершена. Проверьте результат перед повтором.',
    in_flight: 'Отправка выполняется. Проверьте результат перед повтором.',
    uncertain: 'Результат неизвестен: письмо могло быть принято сервером. Не отправляйте повторно; проверьте Отправленные.',
    unknown: 'Связь прервалась. Сначала проверьте результат этой попытки.',
    failed: 'Письмо не принято сервером. Черновик сохранён.',
  };
  return labels[status];
}

export class SendGuard {
  busy = false;
  begin(): boolean { if (this.busy) return false; this.busy = true; return true; }
  end(): void { this.busy = false; }
}

export async function retrySendRequest(pending: PendingSend, intent: ComposeIntent): Promise<SendRequest> {
  if (!pending.retry_same_key) throw new Error('Сначала проверьте состояние предыдущей попытки.');
  const payload = buildSendRequest(pending.request_id, { ...intent, selectionRevision: pending.selection_revision });
  if (await intentFingerprint(payload) !== pending.fingerprint) {
    throw new Error('Для повтора с тем же ID восстановите исходный текст, тему и цель ответа. Новая попытка заблокирована до уточнения результата.');
  }
  return payload;
}

export interface SendLockPort {
  request<T>(name: string, callback: () => T | Promise<T>): Promise<T>;
}
function sendLocks(locks?: SendLockPort): SendLockPort {
  const manager = locks || (typeof navigator !== 'undefined' ? navigator.locks : undefined);
  if (!manager) throw new Error('Браузер не поддерживает безопасную блокировку отправок между вкладками. Отправка отключена.');
  return manager;
}
export function supportsSendLock(): boolean { return typeof navigator !== 'undefined' && !!navigator.locks; }
export async function claimPending(key: string, proposed: PendingSend, storage: Storage = localStorage, locks?: SendLockPort): Promise<{ applied: boolean; pending: PendingSend }> {
  return sendLocks(locks).request('email-messenger-send-lock:' + key, () => {
    const current = readPending(key, storage);
    if (current) return { applied: false, pending: current };
    savePending(key, proposed, storage);
    return { applied: true, pending: proposed };
  });
}
export async function comparePending(key: string, next: PendingSend | null, expectedId: string, storage: Storage = localStorage, locks?: SendLockPort): Promise<{ applied: boolean; pending: PendingSend | null }> {
  return sendLocks(locks).request('email-messenger-send-lock:' + key, () => {
    const current = readPending(key, storage);
    if (!current || current.request_id !== expectedId) return { applied: false, pending: current };
    savePending(key, next, storage);
    return { applied: true, pending: next };
  });
}


export function historyPollingNeeded(value: { send_status?: SendStatus; status?: SendStatus; sent_job_state?: string; sent_persistence?: SentPersistenceStatus }): boolean {
  return (value.status || value.send_status) === 'accepted' && value.sent_persistence !== 'persisted'
    && (value.sent_job_state === 'pending' || value.sent_job_state === 'probing');
}
export function mergeHistoryRecord(current: SendRecord | null, incoming: SendRecord): SendRecord | null {
  if (!current || current.request_id !== incoming.request_id) return current;
  if (current.status === 'accepted' && incoming.status !== 'accepted') return current;
  if (current.sent_persistence === 'persisted' && incoming.sent_persistence !== 'persisted') return current;
  return { ...current, ...incoming };
}
export function mergeHistoryMessage(message: Message, incoming: SendRecord): Message {
  if (message.send_request_id !== incoming.request_id || incoming.status !== 'accepted') return message;
  if (message.sent_persistence === 'persisted' && incoming.sent_persistence !== 'persisted') return message;
  return { ...message, send_status: incoming.status, send_reconciled: incoming.reconciled,
    sent_persistence: incoming.sent_persistence, sent_reason_code: incoming.sent_reason_code,
    sent_job_state: incoming.sent_job_state, sent_automatic: incoming.sent_automatic };
}
