export type SentJobState = 'none' | 'reserved' | 'pending' | 'probing' | 'waiting_credentials' | 'done' | 'stopped';
export type SentPersistenceStatus = 'pending' | 'persisted' | 'failed' | 'uncertain' | 'not_applicable';
export type Section = 'inbox' | 'dialogs';
export type Coverage = 'partial' | 'complete' | 'stale';
export interface Account { workspace_id?: string; id: string; email: string; provider: string; credential_available: boolean; status: string; last_sync: string | null; error: string | null; coverage: Coverage; freshness: 'current' | 'stale'; limit: number }
export interface Chat { id: string; title: string; kind: 'personal' | 'group' | 'uncertain'; participants: string[]; addresses?: string[]; legacy_chat_ids?: string[]; last_message: string; last_activity: string; unread_count: number; in_inbox: boolean; participated: boolean }
export interface Address { email: string; name: string }
export interface Message { reply_destination?: string | null; id: string; direction: string; subject: string; body: string; body_state?: 'loaded' | 'metadata_only'; body_unavailable_reason?: string | null; size_bytes?: number | null; date: string; from: Address; to: Address[]; cc: Address[]; attachments: { filename: string; content_type: string; size: number }[]; thread_id: string; message_id: string | null; in_reply_to: string | null; references: string[]; in_inbox: boolean; unread: boolean; send_status?: SendStatus; local_send_id?: string; send_reconciled?: boolean; send_request_id?: string; sent_persistence?: SentPersistenceStatus; sent_reason_code?: string; sent_job_state?: SentJobState; sent_automatic?: boolean }
export interface Thread { id: string; subject: string; last_activity: string }
export interface ChatDetail { requested_chat_id?: string; selection_conflict?: boolean; legacy_contexts?: { chat_id: string; address: string; active_thread_id: string | null; selection_revision: number }[]; chat: Chat; messages: Message[]; threads: Thread[]; active_thread_id: string | null; selection_revision?: number; coverage: Coverage }
export interface Session { local_sent_consent?: boolean; providers?: { id: string; title: string }[]; secret_storage: 'keyring' | 'memory'; sending_enabled: boolean; automatic_sent_accounts?: string[]; sent_append_enabled?: boolean; real_send_confirmation?: boolean; real_mail?:boolean }

export type SendStatus = 'accepted' | 'pending' | 'uncertain' | 'failed' | 'in_flight';
export interface SendRequest { request_id: string; chat_id: string; mode: 'new' | 'continue' | 'reply'; body: string; subject?: string; thread_id?: string; reply_message_id?: string; selection_revision?: number }
export interface SendRecord { id: string; request_id: string; status: SendStatus; message_id: string | null; chat_id: string; reason_code?: string; reconciled?: boolean; sent_persistence?: SentPersistenceStatus; sent_reason_code?: string; sent_attempt_count?: number; sent_job_state?: SentJobState; sent_automatic?: boolean }
export interface SendResponse { send: SendRecord; active_thread_id?: string | null }
