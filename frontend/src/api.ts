import type { SendRecord } from './types';
export class ApiError extends Error {
  constructor(message: string, public status: number, public send?: SendRecord, public code?: string) { super(message); this.name = 'ApiError'; }
}
declare global {
  interface Window {
    emailMessengerDesktop?: {request(path: string, options: RequestInit): Promise<Response>};
  }
}
const TOKEN_KEY = 'email-messenger-local-token';
export function consumeToken(location: Pick<Location, 'hash' | 'pathname' | 'search'> = window.location): string {
  if (typeof window !== 'undefined' && window.emailMessengerDesktop) return 'native-ipc'; // marker, not a credential
  const token = new URLSearchParams(location.hash.slice(1)).get('token');
  if (token) {
    sessionStorage.setItem(TOKEN_KEY, token);
    history.replaceState(null, '', `${location.pathname}${location.search}`);
    return token;
  }
  return sessionStorage.getItem(TOKEN_KEY) || '';
}
export function forgetToken() { sessionStorage.removeItem(TOKEN_KEY); }
export async function request<T>(token: string, path: string, options: RequestInit = {}, nativeOverride?: {request(path:string,options:RequestInit):Promise<Response>}): Promise<T> {
  if (!token) throw new ApiError('Откройте локальную ссылку, которую приложение напечатало при запуске.', 401);
  let response: Response;
  try {
    response = nativeOverride ? await nativeOverride.request(path,options) : typeof window !== 'undefined' && window.emailMessengerDesktop ? await window.emailMessengerDesktop.request(path, options) : await fetch(`/api${path}`, { ...options, headers: { ...options.headers, Authorization: `Bearer ${token}`, ...(options.body ? { 'Content-Type': 'application/json' } : {}) }, cache: 'no-store', credentials: 'omit' });
  } catch(error) { if(error instanceof ApiError || (nativeOverride&&error instanceof DOMException&&error.name==='AbortError'))throw error;throw new ApiError('Нет связи с локальным приложением. Проверьте, что оно запущено.', 0); }
  if (!response.ok) {
    let detail = 'Запрос не выполнен. Попробуйте ещё раз.';
    let send: SendRecord | undefined;
    let code: string | undefined;
    try { const data = await response.json(); if (typeof data.code === 'string' && /^[a-z_]{1,64}$/.test(data.code)) code = data.code; if (data.send && typeof data.send.request_id === 'string' && typeof data.send.status === 'string') send = data.send; } catch { /* not a JSON response */ }
    if (response.status === 401) detail = 'Локальная сессия недействительна. Откройте новую ссылку из терминала запуска.';
    throw new ApiError(detail, response.status, send, code);
  }
  try { return await response.json() as T; } catch { throw new ApiError('Не удалось прочитать ответ приложения. Проверьте результат операции.', 0); }
}
export function accountPath(account: string) { return `/accounts/${encodeURIComponent(account)}`; }
export function chatPath(account: string, chat: string) { return `${accountPath(account)}/chats/${encodeURIComponent(chat)}`; }

// Unlock always uses the persisted account provider, never the add-account selector.
export function connectionPayload(provider: string, email: string, password: string, remember: boolean, unlock: boolean) {
  return unlock ? { password, remember } : { provider, email: email.trim(), password, remember };
}
