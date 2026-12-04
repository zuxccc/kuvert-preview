import {ApiError, request as apiRequest} from './api';
/** Native-only transport boundary. No backend port/token is exposed to the renderer. */
type Reply = {status: number; body: unknown};
type NativeCore = {invoke<T>(command: string, args?: Record<string, unknown>): Promise<T>};
declare global { interface Window { __TAURI__?: {core: NativeCore; event?: {listen(name:string, handler:()=>void):Promise<()=>void>}} } }
function core(): NativeCore {
  if (!window.__TAURI__?.core) throw new Error('Native runtime недоступен. Перезапустите приложение.');
  return window.__TAURI__.core;
}
export const desktopUnavailable = 'Почтовый движок Desktop недоступен. Проверьте полноту установки и перезапустите приложение.';
async function invokeMail(args: Record<string, unknown>): Promise<Reply> {
  try {
    return await core().invoke<Reply>('mail_request', args);
  } catch {
    throw new ApiError(desktopUnavailable, 0, undefined, 'desktop_engine_unavailable');
  }
}
let quitting: Promise<void> | null = null;
export function quitDesktop(): Promise<void> {
  if (quitting) return quitting;
  quitting = (async () => {
    const pending: Promise<unknown>[] = [];
    window.dispatchEvent(new CustomEvent('email-messenger-flush-editors', {detail:{waitUntil:(task:Promise<unknown>)=>pending.push(task)}}));
    const results = await Promise.allSettled(pending);
    if (results.some(result=>result.status==='rejected') && !window.confirm('Последние изменения не подтверждены. Закрыть приложение? Локальное восстановление может быть недоступно.')) return;
    await core().invoke('quit_app');
  })().finally(()=>{quitting=null;});
  return quitting;
}
export function installDesktopTransport() {
  void window.__TAURI__?.event?.listen('desktop-quit-requested', () => {
    void quitDesktop().catch(()=>window.alert('Не удалось завершить приложение. Проверьте сохранение черновика.'));
  });
  // Installed by the desktop entrypoint only; the local browser/Web builds are unchanged.
  window.emailMessengerDesktop = {
    async request(path, options) {
      const method = options.method || 'GET';
      if (options.signal?.aborted) throw new DOMException('Aborted', 'AbortError');
      if (options.body != null && typeof options.body !== 'string') throw new Error('Неподдерживаемый запрос.');
      const reply = await invokeMail({method, path, body: options.body ?? null});
      // Cancellation drops the late UI response, never claims the send was cancelled.
      if (options.signal?.aborted) throw new DOMException('Aborted', 'AbortError');
      return new Response(JSON.stringify(reply.body), {status: reply.status, headers:{'Content-Type':'application/json'}});
    },
  };
}

export interface DesktopMailContext {readonly scope:string;readonly generation:number;request<T>(path:string,options?:RequestInit):Promise<T>;dispose():void}
export function desktopMailContext(scope:string,generation:number):DesktopMailContext {
 let active=true;
 const bridge={async request(path:string,options:RequestInit):Promise<Response>{
  if(!active||options.signal?.aborted)throw new DOMException('Workspace changed','AbortError');
  const reply=await invokeMail({method:options.method||'GET',path,body:options.body??null,workspaceGeneration:generation});
  if(!active||options.signal?.aborted)throw new DOMException('Workspace changed','AbortError');
  return new Response(JSON.stringify(reply.body),{status:reply.status,headers:{'Content-Type':'application/json'}});
 }};
 return {scope,generation,dispose(){active=false;},async request<T>(path:string,options:RequestInit={}){const data=await apiRequest<T>('native-ipc',path,options,bridge);if(!active||options.signal?.aborted)throw new DOMException('Workspace changed','AbortError');return data;}};
}
export async function desktopIdentity<T>(path:string,body?:unknown,generation?:number):Promise<T>{
 if(!/^\/identity\/(status|login|activate|local|bind-original|check|devices(?:\/revoke)?|mailboxes(?:\/clear)?)$/.test(path))throw new Error('Identity operation unavailable');
 const reply=await invokeMail({method:body===undefined?'GET':'POST',path,body:body===undefined?null:JSON.stringify(body),...(generation===undefined?{}:{workspaceGeneration:generation})});
 if(reply.status!==200){const code=(reply.body as {code?:string})?.code;throw new Error(code||'profile_unavailable');}
 return reply.body as T;
}
export async function flushDesktopEditors():Promise<void>{
 const pending:Promise<unknown>[]=[];window.dispatchEvent(new CustomEvent('email-messenger-flush-editors',{detail:{waitUntil:(task:Promise<unknown>)=>pending.push(task)}}));
 await Promise.all(pending);
}
