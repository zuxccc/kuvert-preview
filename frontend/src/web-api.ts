import {recordTiming,clearTimings} from './performance';
import { ApiError } from './api';
import type { Session } from './types';

export const syncMessages:Record<string,string> = {sync_timeout:'Почтовый сервер не ответил вовремя. Последняя успешная история сохранена.',sync_dns_failed:'Не удалось определить адрес почтового сервера. Проверьте сеть или VPN.',sync_network_failed:'Соединение с почтовым сервером прервано. Сохранённая история доступна.',sync_auth_failed:'Почтовый сервер отклонил вход. Проверьте пароль приложения.',sync_tls_failed:'Не удалось подтвердить защищённое соединение с почтой.',sync_imap_failed:'Почтовый сервер не подтвердил чтение писем. Сохранённая история доступна.',sync_interrupted:'Обновление прервано. Проверьте состояние подключения.',};
export interface WebMailCapabilities { synthetic_accounts:boolean; read_only:boolean; real_read_accounts?:boolean; network_authorized?:boolean; real_sending?:boolean; development?:boolean; developer?:boolean; onboarding?:boolean; remote_image_proxy?:boolean; confirm_real_send?:boolean; personal_mail_available?:boolean; delivery_scope?:'personal'|'restricted' }
export interface WebMailTransport {
  readonly userId: string;
  readonly sessionId: string;
  request<T>(path: string, options?: RequestInit): Promise<T>;
  dispose(): void;
}
export const webCapabilities: Session = {
  providers: [{id:'yandex',title:'Яндекс (тест)'},{id:'mailru',title:'Mail.ru (тест)'}],
  secret_storage:'memory', sending_enabled:false, automatic_sent_accounts:[],
};
export function createWebTransport(userId: string, sessionId: string, csrf: string, expired: (unavailable: boolean) => void, beforeRequest?: () => Promise<void>): WebMailTransport {
  clearTimings();
  let active = true;
  const pending = new Set<AbortController>();
  return {
    userId, sessionId,
    dispose() { clearTimings();active = false; for (const controller of pending) controller.abort(); pending.clear(); },
    async request<T>(path: string, options: RequestInit = {}): Promise<T> {
      if (!active) throw new DOMException('Session changed', 'AbortError');
      if (!/^\/(accounts(?:[/?]|$)|capabilities$|personal-policy$|synthetic-accounts$|onboard(?:\/status)?$|development(?:[/]|$))/.test(path)) throw new ApiError('Действие пока недоступно в Web.',403);
      const started=performance.now();let serverTiming:string|null=null;
      const operation=path.endsWith('/sync')?'sync':path.endsWith('/send')?'send':path.includes('/draft')?'draft':'read';
      const controller = new AbortController(); pending.add(controller);
      const abort = () => controller.abort();
      options.signal?.addEventListener('abort',abort,{once:true});
      if (options.signal?.aborted) controller.abort();
      // Two sequential protocol probes have a 60s server budget, plus auth,
      // encrypted registration/commit and response headroom. Other requests stay 15s.
      let timedOut=false;
      const timeout=path==='/onboard'?90000:/^\/accounts\/[^/]+\/sync$/.test(path)?120000:/\/messages\/[^/]+\/images$/.test(path)?30000:15000;
      const deadline = setTimeout(()=>{timedOut=true;abort();},(options.method||'GET').toUpperCase()==='POST'?timeout:15000);
      try {
        if(beforeRequest){
          const preflight=performance.now();
          await new Promise<void>((resolve,reject)=>{
            const cancelled=()=>reject(new DOMException('Request cancelled','AbortError'));
            controller.signal.addEventListener('abort',cancelled,{once:true});
            Promise.resolve().then(()=>{if(controller.signal.aborted)throw new DOMException('Request cancelled','AbortError');return beforeRequest();}).then(resolve,reject).finally(()=>controller.signal.removeEventListener('abort',cancelled));
            if(controller.signal.aborted)cancelled();
          });
          if(active)recordTiming('preflight',performance.now()-preflight);
        }
        if(!active||controller.signal.aborted)throw new DOMException('Session changed','AbortError');
        const method = (options.method || 'GET').toUpperCase();
        const send=()=>fetch('/mail'+path,{...options,method,signal:controller.signal,cache:'no-store',credentials:'same-origin',
          headers:{'X-EM-Session':sessionId,...(options.body ? {'Content-Type':'application/json'} : {}),...(!['GET','HEAD'].includes(method) ? {'X-CSRF-Token':csrf} : {})}});
        let response=await send();serverTiming=response.headers.get('Server-Timing');let data=await response.json();
        // Reads and exact idempotent draft CAS mutations can recover a rotated-cookie ACK.
        // Send and all other mutations are NEVER repeated by this transport.
        let draftCAS=false;
        if(method==='PUT'&&/^\/accounts\/[^/]+\/drafts\/[^/?]+$/.test(path)&&typeof options.body==='string'){
          try{const payload=JSON.parse(options.body);draftCAS=typeof payload.mutation_id==='string'&&/^[a-f0-9-]{36}$/i.test(payload.mutation_id)&&Number.isInteger(payload.expected_revision);}catch{/* no safe retry */}
        }
        if(active&&!controller.signal.aborted&&(method==='GET'||draftCAS)&&response.status===409&&data.code==='credential_rotated'){
          response=await send();data=await response.json();
        }
        if (!active || controller.signal.aborted) throw new DOMException('Session changed','AbortError');
        if (!response.ok) {
          const code = typeof data.code === 'string' && /^[a-z_]{1,64}$/.test(data.code) ? data.code : '';
          if (response.status === 401 || ['identity_unavailable','identity_state_unavailable'].includes(code)) expired(response.status !== 401);
          const special: Record<string,string> = {image_request_limited:'Подождите перед повторной загрузкой изображений.',image_proxy_unavailable:'Сервер безопасной загрузки изображений не настроен.',images_unavailable:'Изображения недоступны или не прошли проверку безопасности.',image_timeout:'Загрузка изображений превысила лимит времени.',...syncMessages,onboarding_timeout:'Проверка почтового подключения превысила лимит. Проверяем состояние перед повторной попыткой.',onboarding_busy:'Подключение ещё проверяется. Проверьте его состояние.',personal_mode_unavailable:'Обычный личный режим не разрешён конфигурацией этой среды.',developer_required:'Этот раздел доступен только локальному разработчику.',development_policy_conflict:'Настройки изменились. Обновите сведения среды.',recipient_policy_required:'Для SMTP включите сеть и укажите тестовых получателей.',diagnostic_throttled:'Подождите перед повторной проверкой подключения.',connection_failed_permissions_revoked:'Подключение не подтверждено. Пароль не сохранён, разрешения не включены; проверьте IMAP/SMTP и повторите.',invalid_permission_bundle:'Проверьте набор разрешений.',mail_consent_required:'Подтвердите разрешение на серверную обработку почты.',mail_network_disabled:'Доступ к почтовой сети выключен в локальной конфигурации.',mailbox_not_approved:'Этот ящик не разрешён для локальной проверки.',real_send_disabled:'Отправка и Sent не разрешены конфигурацией этой проверки.',purpose_unavailable:'Это разрешение недоступно в режиме чтения.',mail_busy:'Дождитесь завершения текущего обновления.',mail_account_limit:'Достигнут лимит тестовых подключений.',mail_read_limit:'Для этой проверки доступно не более 50 писем на папку.',fresh_mfa_required:'Подтвердите вход заново для этого действия.',credential_rotated:'Вход обновлён. Обновите данные и проверьте результат действия.',synthetic_address_required:'Используйте только тестовый адрес в домене .test.',mail_account_conflict:'Этот тестовый аккаунт уже подключён к вашему профилю.',permission_conflict:'Разрешения изменены в другой вкладке. Обновите их перед повтором.'};
          const message = special[code] || (response.status === 401 ? 'Сессия истекла или была отозвана. Войдите снова.'
            : response.status === 403 ? 'Нет разрешения на это действие. Проверьте доступ аккаунта.'
            : response.status === 409 ? 'Состояние изменено в другой вкладке. Обновите разрешения и повторите действие.'
            : response.status === 404 ? 'Ресурс недоступен в этом профиле.' : 'Не удалось выполнить запрос. Попробуйте обновить данные.');
          throw new ApiError(message,response.status,undefined,code);
        }
        return data as T;
      } catch (error) {
        if (error instanceof ApiError || !active || options.signal?.aborted) throw error;
        throw new ApiError(timedOut?'Время ожидания ответа истекло. Операция могла завершиться на сервере. Проверьте её результат.':'Соединение прервано. Ответ не получен; операция могла завершиться на сервере.',0,undefined,timedOut?'request_timeout':'network_unavailable');
      } finally { if(active)recordTiming(operation,performance.now()-started,serverTiming);clearTimeout(deadline); options.signal?.removeEventListener('abort',abort); pending.delete(controller); }
    },
  };
}

export type OnboardingState = {state:'connected'|'checking'|'incomplete'|'absent';id?:string};
/** Read-only reconciliation; never repeats onboarding or transmits credentials. */
export async function inspectOnboarding(transport:WebMailTransport,email:string,provider:string):Promise<OnboardingState> {
  const result = await transport.request<OnboardingState>('/onboard/status',{method:'POST',body:JSON.stringify({email:email.trim(),provider})});
  if (!['connected','checking','incomplete','absent'].includes(result.state) || (result.state==='connected'&&!result.id)) throw new ApiError('Не удалось подтвердить состояние подключения.',0);
  return result;
}
