/** Optional plaintext edits; durable minimal operation references remain required for safe sending. */
import {createRecoveryStore} from './recovery';
import {blankDraft} from './drafts';
import type {Draft} from './drafts';
import type {RecoveryRecord,RecoveryStore} from './recovery';
import type {WebMailTransport} from './web-api';
export type RecoveryChoice='enabled'|'disabled'|null;
const volatile=new Map<string,Map<string,RecoveryRecord>>(),epochs=new Map<string,number>();
export function forgetVolatile(owner:string){epochs.set(owner,(epochs.get(owner)||0)+1);for(const name of volatile.keys())if(name.startsWith(owner+':'))volatile.delete(name);}
const fallback=new Map<string,RecoveryChoice>();
export function recoveryChoice(owner:string):RecoveryChoice{try{const v=localStorage.getItem(`email-messenger-recovery-choice:${owner}`);return v==='enabled'||v==='disabled'?v:null;}catch{return fallback.get(owner)||null;}}
export function setRecoveryChoice(owner:string,choice:Exclude<RecoveryChoice,null>){fallback.set(owner,choice);try{localStorage.setItem(`email-messenger-recovery-choice:${owner}`,choice);}catch{/* decision lasts only in this page; no claim of persisted preference */}window.dispatchEvent(new CustomEvent('email-messenger-recovery-preference',{detail:owner}));}
export function webRecovery(web:WebMailTransport,workspace:string):RecoveryStore{
 const namespace=web.userId+':'+workspace,epoch=epochs.get(web.userId)||0;
 function memory(){let rows=volatile.get(namespace);if(!rows){rows=new Map();volatile.set(namespace,rows);}return rows;}
 const full=createRecoveryStore(`email-messenger-web-recovery:${web.userId}:${workspace}`,`email-messenger-web-drafts:${web.userId}:${workspace}`,`web-drafts:${web.userId}:${workspace}`);
 const refs=createRecoveryStore(`email-messenger-web-operations:${web.userId}:${workspace}`,full.channel,`web-drafts:${web.userId}:${workspace}`);
 async function recoveries(account:string,draft?:string){const edits=await full.recoveries(account,draft);const pending=await refs.recoveries(account,draft);const result=[...edits];for(const row of memory().values()){if(row.account!==account||(draft&&row.draft!==draft))continue;const at=result.findIndex(r=>r.key===row.key);if(at<0)result.push(row);else if(result[at].sequence<=row.sequence)result[at]=row;}for(const row of pending){if(result.some(e=>e.key===row.key&&e.request===row.request))continue;let content=row.content;try{const source=await web.request<Draft>(`/accounts/${encodeURIComponent(account)}/drafts/${encodeURIComponent(row.draft)}`);content=source.content;}catch{/* metadata still blocks repeat submission; body requires authenticated server recovery */}result.push({...row,content});}return result;}
 return {...full,recoveries,
  async bufferEdit(row:RecoveryRecord){if((epochs.get(web.userId)||0)===epoch){const old=memory().get(row.key);if(!old||old.sequence<=row.sequence)memory().set(row.key,{...row,content:{...row.content}});}if(row.request)await refs.bufferEdit({...row,content:blankDraft()});if(recoveryChoice(web.userId)==='enabled')await full.bufferEdit(row);},
  async acknowledge(row:RecoveryRecord){const old=memory().get(row.key);if(old?.sequence===row.sequence&&!old.request)memory().delete(row.key);await full.acknowledge(row);await refs.acknowledge(row);},
  async resolveBufferedRequest(row:RecoveryRecord){const old=memory().get(row.key);if(old?.sequence===row.sequence&&old.request===row.request)memory().delete(row.key);await full.resolveBufferedRequest(row);await refs.resolveBufferedRequest(row);},
  async removeDeletedRecovery(account,items,confirmed){for(const old of confirmed||[]){const row=memory().get(old.key);if(row?.account===account&&row.sequence===old.sequence&&!row.request)memory().delete(old.key);}await full.removeDeletedRecovery(account,items,confirmed);await refs.removeDeletedRecovery(account,items,confirmed);},
 };
}
