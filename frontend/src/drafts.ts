import type { SendRecord } from './types';
export interface DraftContent {
  recipient_text: string; subject: string; body: string; topic_chosen?: boolean; mode: 'new' | 'reply' | 'continue';
  chat_id: string | null; compose_thread_id: string | null; reply_message_id: string | null;
  selection_revision: number | null;
}
export interface Draft {
  account_id: string; draft_id: string; revision: number; completed: number;
  active_request: string | null; context_key: string; updated: string; content: DraftContent;
  send: SendRecord | null;
}
export interface DraftSummary extends Omit<Draft, 'content'> { subject: string; recipient: string }
export function blankDraft(recipient = '', chat: string | null = null, thread: string | null = null): DraftContent {
  return { recipient_text: recipient, subject: '', body: '', topic_chosen: !chat || !!thread, mode: thread ? 'continue' : 'new',
    chat_id: chat, compose_thread_id: thread, reply_message_id: null, selection_revision: null };
}
export function isLocked(draft: Draft | null): boolean {
  return !!draft?.completed || !!draft?.send && draft.send.status !== 'failed';
}
export const FAILURE_MESSAGE = 'Не удалось отправить письмо. Оно сохранено в черновиках';
export const UNKNOWN_MESSAGE = 'Не удалось подтвердить отправку. Письмо сохранено, но повторная отправка пока недоступна';

export function hasUserContent(content: DraftContent): boolean {
  return !!content.body.trim() || (content.chat_id ? content.mode === 'new' && !!content.subject.trim() : !!content.recipient_text.trim() || !!content.subject.trim());
}
