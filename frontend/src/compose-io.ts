import type { RecoveryStore } from './recovery';
export interface ComposerIO {
 request<T>(token:string,path:string,options?:RequestInit):Promise<T>;
 recovery:RecoveryStore;
 web:boolean;
 legacyNamespace?:string;
 localEdits?:()=>boolean;
}
