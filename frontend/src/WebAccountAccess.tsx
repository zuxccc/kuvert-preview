import {useEffect,useRef,useState} from 'react';
import type {FormEvent} from 'react';
import type {WebMailTransport,WebMailCapabilities} from './web-api';
import {inspectOnboarding} from './web-api';
import {errorText} from './messages';
import {Dialog} from './ui';
import PersonalMailSettings from './PersonalMailSettings';
export interface Permission{purpose:string;enabled:boolean;epoch:number}
const labels:Record<string,string>={interactive_read:'Чтение и обновление почты',mail_send:'Отправка писем',sent_persistence:'Сохранение отправленных'};
/** Metadata only, loaded on demand; no arbitrary-folder mail projection. */
function ServerFolders({transport,account,canRead}:{transport:WebMailTransport;account:string;canRead:boolean}){
 const [open,setOpen]=useState(false),[revision,setRevision]=useState(0),[folders,setFolders]=useState<{name:string;role:string}[]>([]),[loading,setLoading]=useState(false),[error,setError]=useState('');
 useEffect(()=>{
  if(!open||!canRead)return;
  const controller=new AbortController();setLoading(true);setError('');
  void transport.request<{folders:{name:string;role:string}[]}>(`/accounts/${encodeURIComponent(account)}/folders`,{signal:controller.signal})
   .then(data=>{if(!controller.signal.aborted)setFolders(data.folders);})
   .catch(problem=>{if(!controller.signal.aborted)setError(errorText(problem));})
   .finally(()=>{if(!controller.signal.aborted)setLoading(false);});
  return()=>controller.abort();
 },[transport,account,canRead,open,revision]);
 return <details onToggle={event=>setOpen(event.currentTarget.open)}><summary>Папки сервера · сведения</summary><p>Входящие и Диалоги — представления контактов, не выбор произвольной папки сервера.</p>{canRead?<><button disabled={loading} onClick={()=>setRevision(value=>value+1)}>Обновить папки</button>{loading&&<small role="status">Проверяем папки…</small>}{error&&<p role="alert">{error}</p>}{folders.map(folder=><div key={folder.name}>{folder.name}</div>)}</>:<p>Для просмотра разрешите чтение.</p>}</details>;
}
export default function WebAccountAccess({transport,account,onClose,onConnected,onPermissions,realRead=false,initialTab='permissions',onRefresh,onSync}:{realRead?:boolean;transport:WebMailTransport;account:string|null;onClose:()=>void;onConnected:(id:string)=>void;onPermissions:(rows:Permission[])=>void;initialTab?:string;onRefresh?:()=>void;onSync?:()=>void}){
 const [email,setEmail]=useState(''),[provider,setProvider]=useState('yandex'),[password,setPassword]=useState(''),[consent,setConsent]=useState(false),[notice,setNotice]=useState('');
 const [rows,setRows]=useState<Permission[]>([]),[desired,setDesired]=useState<Record<string,boolean>>({}),[available,setAvailable]=useState(false),[busy,setBusy]=useState(true),[error,setError]=useState('');
 const [personalAvailable,setPersonalAvailable]=useState(false);
 const [realSending,setRealSending]=useState(false),[onboarding,setOnboarding]=useState(false),[tab,setTab]=useState(initialTab),[management,setManagement]=useState(false);
 const [consentSend,setConsentSend]=useState(true),[consentSent,setConsentSent]=useState(true),[info,setInfo]=useState<{email:string;provider:string;enabled?:number;credential_available?:boolean}|null>(null);
 const alive=useRef(true),generation=useRef(0);
 const [uncertain,setUncertain]=useState(false);
 function apply(values:Permission[]){setRows(values);setDesired(Object.fromEntries(values.map(r=>[r.purpose,!!r.enabled])));onPermissions(values);}
 useEffect(()=>{const controller=new AbortController();alive.current=true;generation.current++;setBusy(true);void Promise.all([transport.request<WebMailCapabilities>('/capabilities',{signal:controller.signal}),account?transport.request<{permissions:Permission[]}>(`/accounts/${encodeURIComponent(account)}/permissions`,{signal:controller.signal}):Promise.resolve(null),account?transport.request<{accounts:{id:string;email:string;provider:string;enabled?:number;credential_available?:boolean}[]}>('/accounts',{signal:controller.signal}):Promise.resolve(null)]).then(([cap,data,accounts])=>{if(controller.signal.aborted)return;setPersonalAvailable(!!cap.personal_mail_available);setOnboarding(!!cap.onboarding);setRealSending(!!cap.real_sending);setAvailable(realRead?!!cap.real_read_accounts&&!!cap.network_authorized:cap.synthetic_accounts);if(data)apply(data.permissions);setInfo(accounts?.accounts.find(a=>a.id===account)||null);}).catch(e=>{if(!controller.signal.aborted)setError(errorText(e));}).finally(()=>{if(!controller.signal.aborted)setBusy(false);});return()=>{alive.current=false;generation.current++;controller.abort();};},[transport,account]);
 async function reload(){if(!account)return;setBusy(true);setError('');try{const data=await transport.request<{permissions:Permission[]}>(`/accounts/${encodeURIComponent(account)}/permissions`);if(alive.current)apply(data.permissions);}catch(e){if(alive.current)setError(errorText(e));}finally{if(alive.current)setBusy(false);}}
 async function change(row:Permission){if(onboarding){setDesired(v=>({...v,[row.purpose]:!v[row.purpose]}));return;}setBusy(true);setError('');try{const d=await transport.request<{permissions:Permission[]}>(`/accounts/${account}/permissions/${row.purpose}`,{method:'PUT',body:JSON.stringify({enabled:!row.enabled,expected_epoch:row.epoch})});if(alive.current)apply(d.permissions);}catch(e){if(alive.current)setError(errorText(e));}finally{if(alive.current)setBusy(false);}}
 const dirty=rows.some(r=>!!r.enabled!==desired[r.purpose]);
 async function bundle(){if(!account)return;const changed=rows.filter(r=>!!r.enabled!==desired[r.purpose]);setBusy(true);setError('');try{const d=await transport.request<{permissions:Permission[]}>(`/accounts/${account}/permission-bundle`,{method:'PUT',body:JSON.stringify({desired:Object.fromEntries(changed.map(r=>[r.purpose,desired[r.purpose]])),expected:Object.fromEntries(changed.map(r=>[r.purpose,r.epoch]))})});if(alive.current){apply(d.permissions);setNotice('Разрешения сохранены.');}}catch(e){if(alive.current)setError(errorText(e));}finally{if(alive.current)setBusy(false);}}
 async function inspect(address=email,selectedProvider=provider,epoch=generation.current){
  const result=await inspectOnboarding(transport,address,selectedProvider);
  if(!alive.current||generation.current!==epoch)return 'stale';
  if(result.state==='connected'){setUncertain(false);onConnected(result.id!);}
  else if(result.state==='checking'){setUncertain(true);setError('Проверка ещё выполняется. Не подключайте ящик повторно; проверьте состояние немного позже.');}
  else {setUncertain(false);setError('Подключение не завершено. Можно явно повторить попытку с паролем приложения.');}
  return result.state;
 }
 async function verifyResult(){const epoch=generation.current;setBusy(true);try{await inspect(email,provider,epoch);}catch(e){if(alive.current&&generation.current===epoch)setError('Результат подключения пока неизвестен. Проверьте соединение и состояние; повторная отправка не выполнялась. '+errorText(e));}finally{if(alive.current&&generation.current===epoch)setBusy(false);}}
 async function connect(event:FormEvent){
  event.preventDefault();if(busy||uncertain||(realRead&&!consent))return;
  if(!realRead&&!email.trim().toLowerCase().endsWith('.test')){setError('Используйте тестовый адрес в домене .test.');return;}
  const secret=password,address=email.trim(),selectedProvider=provider,epoch=generation.current;
  const current=()=>alive.current&&generation.current===epoch;
  setPassword('');setBusy(true);setError('');
  try{
   if(onboarding){
    // Also reconcile after reload/re-login before creating another enrollment.
    setUncertain(true);
    const state=await inspect(address,selectedProvider,epoch);
    if(state==='connected'||state==='checking'||state==='stale')return;
    if(!current())return;setError('');setUncertain(true);
   }
   const d=await transport.request<{id:string}>(onboarding?'/onboard':realRead?'/accounts':'/synthetic-accounts',{method:'POST',body:JSON.stringify({email:address,provider:selectedProvider,...(realRead?{password:secret,server_read_consent:true,...(onboarding?{read:true,send:consentSend,sent:consentSent}:{})}:{})})});
   if(current()){setUncertain(false);onConnected(d.id);}
  }catch(e){
   if(!current())return;
   if(onboarding){
    setUncertain(true);setError('Проверяем результат подключения…');
    try{const state=await inspect(address,selectedProvider,epoch);if(current()&&(state==='absent'||state==='incomplete'))setError(errorText(e)+' Подключение не завершено. Повторите попытку только явно, с паролем приложения.');}catch{if(current())setError('Результат подключения неизвестен. Проверьте состояние перед повторной попыткой. '+errorText(e));}
   }else setError(errorText(e));
  }finally{if(current())setBusy(false);}
 }
 async function replace(event:FormEvent){event.preventDefault();if(!account||!consent)return;const secret=password;setPassword('');setBusy(true);setError('');try{await transport.request(`/accounts/${account}/credentials`,{method:'PUT',body:JSON.stringify({password:secret,server_read_consent:true})});if(alive.current){setNotice('Пароль обновлён. Проверьте подключение.');setManagement(false);await reload();}}catch(e){if(alive.current)setError(errorText(e));}finally{if(alive.current)setBusy(false);}}
 async function revoke(disconnect=false){if(!account||!window.confirm(disconnect?'Отключить аккаунт и отозвать доступ? Серверные письма, история и черновики не удаляются.':'Удалить сохранённый пароль и отозвать разрешения? История и черновики сохранятся.'))return;setBusy(true);try{await transport.request(`/accounts/${account}${disconnect?'':'/credentials'}`,{method:'DELETE'});if(alive.current){apply([]);setNotice(disconnect?'Аккаунт отключён.':'Доступ отозван.');if(disconnect){onRefresh?.();onClose();}else await reload();}}catch(e){if(alive.current)setError(errorText(e));}finally{if(alive.current)setBusy(false);}}
 async function operation(kind:'sync'|'check'){if(!account)return;setBusy(true);setError('');try{if(kind==='sync'){await transport.request(`/accounts/${account}/sync`,{method:'POST',body:'{}'});setNotice('Почта обновлена.');onRefresh?.();}else{const result=await transport.request<{ok:boolean}>(`/accounts/${account}/connection-check/imap`,{method:'POST',body:'{}'});setNotice(result.ok?'IMAP: подключение подтверждено. Письма не изменялись.':'Подключение не подтверждено. Проверьте пароль приложения.');}}catch(e){if(alive.current)setError(errorText(e));}finally{if(alive.current)setBusy(false);}}
 const consentField=<label className="checkbox-label"><input type="checkbox" aria-label="Разрешаю серверное чтение почты" checked={consent} onChange={e=>setConsent(e.target.checked)} disabled={busy||!available}/>{onboarding?'Разрешаю серверный доступ согласно выбранным ниже разрешениям и хранение пароля приложения в зашифрованном vault.':'Разрешаю хранить пароль приложения на сервере и читать почту при включённом разрешении.'} Сервер и его администратор технически имеют доступ к данным.</label>;
 const passwordField=<label>Пароль приложения<input type="password" aria-label="Пароль приложения" autoComplete="off" value={password} onChange={e=>setPassword(e.target.value)} required disabled={busy||!available}/></label>;
 return <Dialog title={account?'Почтовый аккаунт':onboarding?'Добавить почту':realRead?'Подключение для чтения':'Тестовое подключение'} closeLabel="Закрыть управление аккаунтом" onClose={onClose} busy={busy} dirty={dirty||!!password}>
 {notice&&<p role="status">{notice}</p>}{error&&<p role="alert" className="error-notice">{error}</p>}
 {!account&&personalAvailable&&<PersonalMailSettings transport={transport} onChanged={()=>{void transport.request<WebMailCapabilities>('/capabilities').then(cap=>{if(alive.current)setAvailable(!!cap.network_authorized);}).catch(e=>{if(alive.current)setError(errorText(e));});onRefresh?.();}}/>}
 {account?<><nav className="settings-tabs" aria-label="Настройки почтового аккаунта">{[['general','Общие'],['permissions','Разрешения'],['manage','Управление']].map(([key,label])=><button key={key} aria-current={tab===key?'page':undefined} onClick={()=>setTab(key)}>{label}</button>)}</nav>
 {tab==='general'&&<section className="settings-content"><h3>{info?.email||'Почтовый аккаунт'}</h3><p>{info?.provider==='mailru'?'Mail.ru':'Яндекс'} · {info?.enabled===0?'Отключён':info?.credential_available?'Доступ сохранён':'Нужна авторизация'}</p><div className="button-row"><button disabled={busy||!rows.some(r=>r.purpose==='interactive_read'&&r.enabled)} onClick={()=>{if(onSync){onClose();onSync();}else void operation('sync');}}>Обновить почту</button><button disabled={busy||!onboarding||!available||!rows.some(r=>r.purpose==='interactive_read'&&r.enabled)} onClick={()=>void operation('check')}>Проверить подключение</button></div><ServerFolders transport={transport} account={account} canRead={rows.some(row=>row.purpose==='interactive_read'&&row.enabled)}/><details><summary>Как используется серверный доступ</summary><p>Сервер подключается к провайдеру от вашего имени в пределах разрешений. Пароль хранится зашифрованным в vault и не возвращается в браузер.</p></details></section>}
 {tab==='permissions'&&<><div className="permission-list">{rows.filter(row=>Object.keys(labels).includes(row.purpose)).map(row=><label key={row.purpose}><input type="checkbox" aria-label={!onboarding&&realRead&&row.purpose==='mail_send'?(realSending?'Отправка тестовым адресатам':'Отправка — выключена до N2-C2'):!realRead&&row.purpose==='mail_send'?'Отправка синтетических писем':labels[row.purpose]||'Функция ещё недоступна'} checked={onboarding?!!desired[row.purpose]:!!row.enabled} disabled={busy||(!row.enabled&&!Object.keys(labels).includes(row.purpose))||(!onboarding&&realRead&&!realSending&&row.purpose!=='interactive_read'&&!row.enabled)} onChange={()=>void change(row)}/>{labels[row.purpose]||'Функция ещё не реализована'}</label>)}</div>{onboarding&&<button className="primary-button" disabled={busy||!dirty} onClick={()=>void bundle()}>Сохранить разрешения</button>}<div className="button-row"><button disabled={busy} onClick={()=>void reload()}>Обновить разрешения</button><button disabled={busy||dirty} onClick={onClose}>Готово</button></div></>}
 {tab==='manage'&&<section className="settings-content">{realRead&&<><button onClick={()=>setManagement(v=>!v)}>Изменить пароль приложения</button>{management&&<form onSubmit={e=>void replace(e)}><h3>Обновить пароль приложения</h3>{passwordField}{consentField}<button className="primary-button" disabled={busy||!available||!consent||!password}>Обновить пароль приложения</button></form>}<button className="destructive" disabled={busy} onClick={()=>void revoke()}>Отозвать почтовый доступ</button></>}<button className="destructive" disabled={busy} onClick={()=>void revoke(true)}>Отключить аккаунт</button><small>История и черновики не удаляются.</small></section>}</>
 :<form onSubmit={e=>void connect(e)}><p>{realRead?'Подключите тестовый ящик Яндекса или Mail.ru с паролем приложения. Вы сами выбираете доступ.':'Только синтетические адреса .test; настоящие подключения выключены.'}</p><label>Провайдер<select aria-label="Провайдер тестовой почты" value={provider} onChange={e=>setProvider(e.target.value)} disabled={busy||uncertain}><option value="yandex">Яндекс</option><option value="mailru">Mail.ru</option></select></label><label>{realRead?'Почтовый адрес':'Тестовый адрес'}<input type="email" aria-label={realRead?'Почтовый адрес':'Тестовый адрес'} required disabled={busy||uncertain} value={email} onChange={e=>setEmail(e.target.value)}/></label>{realRead&&<>{passwordField}{consentField}{onboarding&&<fieldset><legend>Разрешения этого ящика</legend><label><input type="checkbox" checked disabled/>Чтение писем</label><label><input aria-label="Разрешить отправку при подключении" type="checkbox" checked={consentSend} onChange={e=>setConsentSend(e.target.checked)}/>Отправка писем</label><label><input aria-label="Разрешить Sent при подключении" type="checkbox" checked={consentSent} onChange={e=>setConsentSent(e.target.checked)}/>Сохранение отправленных</label></fieldset>}</>}<button className="primary-button" disabled={busy||uncertain||!available||(realRead&&(!consent||!password))}>{onboarding?'Подключить':realRead?'Сохранить подключение':'Создать тестовый аккаунт'}</button>{!busy&&!available&&<p role="status">{realRead?(personalAvailable?'Включите личный режим выше, затем подключите ящик.':'Почтовая сеть выключена. Настройте её в разделе разработчика.'):'Синтетические адаптеры выключены.'}</p>}</form>}{uncertain&&!busy&&<button type="button" onClick={()=>void verifyResult()}>Проверить результат подключения</button>}{busy&&<p role="status">Проверяем…</p>}
 </Dialog>;
}
