// Bounded memory-only numeric diagnostics; no URLs, identities, content or storage.
const allowed=new Set(['sync','send','draft','read','preflight','render']);
const phases=new Set(['request','auth','policy','workspace','dns','tcp','tls','imap_auth','folders','search','fetch','mime','sqlite','core','queue']);
const records:{operation:string;ms:number;server?:Record<string,number>}[]=[];
export function recordTiming(operation:string,ms:number,header:string|null=null){
 if(!allowed.has(operation)||!Number.isFinite(ms))return;
 const server:Record<string,number>={};
 for(const item of (header||'').split(',')){const match=item.trim().match(/^([a-z_]+);dur=([\d.]+)$/);if(match&&phases.has(match[1])&&Number.isFinite(Number(match[2])))server[match[1]]=Number(match[2]);}
 records.push({operation,ms:Math.round(Math.max(0,ms)*1000)/1000,...(Object.keys(server).length?{server}:{})});if(records.length>75)records.shift();
}
export function timingSnapshot(){return records.map(record=>({...record,server:record.server?{...record.server}:undefined}));}
export function clearTimings(){records.length=0;}
