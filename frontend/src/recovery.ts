/** Unacknowledged editor recovery only; never a send queue. Native IndexedDB. */
import type { DraftContent } from './drafts';
export interface RecoveryRecord {
  key: string; account: string; draft: string; writer: string; sequence: number;
  revision: number; content: DraftContent; updated: number; request?: string;
}
const MAX_BYTES = 512 * 1024;
const MAX_TOTAL = 8 * 1024 * 1024;
const TTL = 14 * 24 * 60 * 60 * 1000;
export function validRecovery(record: RecoveryRecord, now = Date.now()): boolean {
  return record.updated <= now + 60000 && now - record.updated < TTL;
}
export interface DeletedDraft { draft_id: string; expected_revision: number }
export function createRecoveryStore(databaseName: string, channel: string, prefix = 'drafts') {
const events={inspect:`${prefix}-inspect`,freeze:`${prefix}-freeze`,unfreeze:`${prefix}-unfreeze`,deleted:`${prefix}-deleted`};
function database(): Promise<IDBDatabase> {
  return new Promise((resolve, reject) => {
    const open = indexedDB.open(databaseName, 2);
    open.onupgradeneeded = () => { if (!open.result.objectStoreNames.contains('edits')) open.result.createObjectStore('edits', { keyPath: 'key' }); if (!open.result.objectStoreNames.contains('deleted')) open.result.createObjectStore('deleted', { keyPath: 'key' }); };
    open.onsuccess = () => resolve(open.result);
    open.onerror = () => reject(new Error('recovery_unavailable'));
    open.onblocked = () => reject(new Error('recovery_unavailable'));
  });
}
async function recoveries(account: string, draft?: string): Promise<RecoveryRecord[]> {
  const db = await database();
  try {
    return await new Promise((resolve, reject) => {
      const tx = db.transaction('edits', 'readwrite');
      const store = tx.objectStore('edits');
      const get = store.getAll();
      let rows: RecoveryRecord[] = [];
      get.onsuccess = () => {
        rows = (get.result as RecoveryRecord[]).filter(row => {
          // Never silently evict a potentially unresolved request.
          if (row.account !== account) return false;
          if (!validRecovery(row) && !row.request) { store.delete(row.key); return false; }
          return !draft || row.draft === draft;
        });
      };
      tx.oncomplete = () => resolve(rows);
      tx.onabort = tx.onerror = () => reject(new Error('recovery_unavailable'));
    });
  } finally { db.close(); }
}
async function bufferEdit(record: RecoveryRecord): Promise<void> {
  const size = new TextEncoder().encode(JSON.stringify(record)).byteLength;
  if (size > MAX_BYTES) throw new Error('recovery_limit');
  const db = await database();
  try {
    await new Promise<void>((resolve, reject) => {
      const tx = db.transaction(['edits', 'deleted'], 'readwrite');
      const store = tx.objectStore('edits');
      const tombstone = tx.objectStore('deleted').get(`${record.account}/${record.draft}`);
      tombstone.onsuccess = () => { if (tombstone.result) tx.abort(); };
      const all = store.getAll();
      all.onsuccess = () => {
        let total = size;
        for (const row of all.result as RecoveryRecord[]) {
          if (row.account === record.account && !validRecovery(row) && !row.request) { store.delete(row.key); continue; }
          if (row.key !== record.key) total += new TextEncoder().encode(JSON.stringify(row)).byteLength;
          if (row.key === record.key && row.sequence > record.sequence) { tx.abort(); return; }
        }
        if (total > MAX_TOTAL) { tx.abort(); return; }
        store.put(record);
      };
      tx.oncomplete = () => resolve();
      tx.onabort = tx.onerror = () => reject(new Error('recovery_unavailable'));
    });
  } finally { db.close(); }
}
async function acknowledge(record: RecoveryRecord): Promise<void> {
  const db = await database();
  try {
    await new Promise<void>((resolve, reject) => {
      const tx = db.transaction('edits', 'readwrite');
      const store = tx.objectStore('edits');
      const get = store.get(record.key);
      get.onsuccess = () => {
        const current = get.result as RecoveryRecord | undefined;
        if (current && current.sequence === record.sequence && !current.request) store.delete(record.key);
      };
      tx.oncomplete = () => resolve();
      tx.onabort = tx.onerror = () => reject(new Error('recovery_unavailable'));
    });
  } finally { db.close(); }
}
async function resolveBufferedRequest(record: RecoveryRecord): Promise<void> {
  // Only called after authoritative terminal outcome, not a timeout.
  await acknowledge({ ...record, request: undefined });
  const db = await database();
  try {
    await new Promise<void>((resolve, reject) => {
      const tx = db.transaction('edits', 'readwrite'); const store = tx.objectStore('edits');
      const get = store.get(record.key);
      get.onsuccess = () => {
        const current = get.result as RecoveryRecord | undefined;
        if (current?.sequence === record.sequence && current.request === record.request) store.delete(record.key);
      };
      tx.oncomplete = () => resolve(); tx.onabort = tx.onerror = () => reject(new Error('recovery_unavailable'));
    });
  } finally { db.close(); }
}

async function removeDeletedRecovery(account: string, items: DeletedDraft[], confirmed: Pick<RecoveryRecord, 'key' | 'sequence'>[] = []): Promise<void> {
  const ids = new Set(items.map(item => item.draft_id));
  const db = await database();
  try {
    await new Promise<void>((resolve, reject) => {
      const tx = db.transaction(['edits','deleted'], 'readwrite');
      for (const draft of ids) tx.objectStore('deleted').put({ key: `${account}/${draft}` });
      const store = tx.objectStore('edits'); const all = store.getAll();
      all.onsuccess = () => { for (const row of all.result as RecoveryRecord[]) if (row.account === account && ids.has(row.draft) && confirmed.some(old => old.key === row.key && old.sequence === row.sequence)) store.delete(row.key); };
      tx.oncomplete = () => resolve(); tx.onabort = tx.onerror = () => reject(new Error('recovery_cleanup_failed'));
    });
  } finally { db.close(); }
}
function announceDeleted(account: string, items: DeletedDraft[], token: string) {
  const message = { account, items, token };
  window.dispatchEvent(new CustomEvent(events.deleted, { detail: message }));
  if (typeof BroadcastChannel !== 'undefined') { const broadcast = new BroadcastChannel(channel); broadcast.postMessage(message); broadcast.close(); }
}

return { recoveries,bufferEdit,acknowledge,resolveBufferedRequest,removeDeletedRecovery,announceDeleted,events,channel };
}
export type RecoveryStore = ReturnType<typeof createRecoveryStore>;
export const localRecovery = createRecoveryStore('email-messenger-draft-recovery','email-messenger-drafts');
export const { recoveries,bufferEdit,acknowledge,resolveBufferedRequest,removeDeletedRecovery,announceDeleted } = localRecovery;
