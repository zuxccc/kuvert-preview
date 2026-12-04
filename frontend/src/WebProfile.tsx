import Notification from './Notification';
import type {NoticeTone} from './Notification';
import Brand from './Brand';
import {ThemeButton} from './appearance';
import { useEffect, useRef, useState } from 'react';
import App from './App';
import {Menu,openSettings} from './ui';
import {recoveryChoice,forgetVolatile} from './web-recovery';
import { createWebTransport } from './web-api';
import type { WebMailTransport } from './web-api';
interface ProfileSession {
 profile:{id:string;status:string;created:number;username?:string};
 session:{id:string;assurance:string;expires:number;renewal?:boolean;credential_expires?:number;remembered?:boolean;fresh_mfa_until?:number};
 csrf_token:string;
}
const EXPIRED='Сессия истекла или была отозвана. Войдите снова. Подтверждённые черновики сохранены на сервере; последние изменения проверяйте через браузерное восстановление после входа.';
export default function WebProfile(){
 const [session,setSession]=useState<ProfileSession|null>(null),[transport,setTransport]=useState<WebMailTransport|null>(null);
 const [selfService,setSelfService]=useState(false),[hasDevices,setHasDevices]=useState(false);
 const [noticeTone,setNoticeTone]=useState<NoticeTone>('info');
 const [nativeRemember,setNativeRemember]=useState(false),[development,setDevelopment]=useState(false);
 const [busy,setBusy]=useState(true),[notice,setNotice]=useState(''),[remember,setRemember]=useState(false),[supportsRemember,setSupportsRemember]=useState(false);
 const mail=useRef<WebMailTransport|null>(null),active=useRef<ProfileSession|null>(null),generation=useRef(0);
 const pending=useRef<AbortController|null>(null),channel=useRef<BroadcastChannel|null>(null);
 const initialError=useRef(new URLSearchParams(location.search).get('auth_error'));
 const renewalTask=useRef<Promise<void>|null>(null),lastActivity=useRef(0),nextRenew=useRef(0);
 const preflight=useRef<()=>Promise<void>>(async()=>{});
 const deviceRequest=useRef(async<T,>(_path:string,_options:RequestInit={}):Promise<T>=>{throw new Error('Profile unavailable');});
 deviceRequest.current=async<T,>(path:string,options:RequestInit={}):Promise<T>=>{
  if(!/^\/(devices(?:\/revoke)?|mailboxes)$/.test(path))throw new Error('Operation unavailable');
  const epoch=generation.current,initial=active.current;if(!initial)throw new Error('Sign in required');await preflight.current();
  if(epoch!==generation.current||active.current?.session.id!==initial.session.id)throw new DOMException('Session changed','AbortError');
  const current=active.current!;
  const controller=new AbortController(),abort=()=>controller.abort(),deadline=setTimeout(abort,15000);if(options.signal?.aborted)abort();options.signal?.addEventListener('abort',abort,{once:true});
  try {
  const response=await fetch('/identity'+path,{...options,signal:controller.signal,credentials:'same-origin',cache:'no-store',headers:{'Content-Type':'application/json','X-CSRF-Token':current.csrf_token,'X-EM-Session':current.session.id}});
  if(epoch!==generation.current||active.current?.session.id!==initial.session.id)throw new DOMException('Session changed','AbortError');
  if(response.status===401){endSession(EXPIRED);throw new Error('Expired');}
  if(!response.ok)throw new Error('Profile request failed');const data=await response.json() as T;if(epoch!==generation.current||active.current?.session.id!==initial.session.id)throw new DOMException('Session changed','AbortError');return data;
  }finally{clearTimeout(deadline);options.signal?.removeEventListener('abort',abort);}
 };
 const deviceBridge=useRef(<T,>(path:string,options?:RequestInit)=>deviceRequest.current<T>(path,options));
 function closeMail(){mail.current?.dispose();mail.current=null;setTransport(null);}
 function endSession(message:string){setNoticeTone('warning');++generation.current;pending.current?.abort();closeMail();active.current=null;setSession(null);setBusy(false);setNotice(message);}
 function accept(data:ProfileSession,epoch:number){
  active.current=data;lastActivity.current=document.visibilityState==='visible'?Date.now():0;nextRenew.current=Date.now()+1000;setSession(data);
  const next=createWebTransport(data.profile.id,data.session.id,data.csrf_token,unavailable=>{
   if(epoch===generation.current)endSession(unavailable?'Сервис входа временно недоступен. Доступ закрыт до восстановления связи.':EXPIRED);
  },async()=>{if(epoch!==generation.current)throw new DOMException('Session changed','AbortError');await preflight.current();if(epoch!==generation.current)throw new DOMException('Session changed','AbortError');});mail.current=next;setTransport(next);
  channel.current?.postMessage({type:'session-changed',session:data.session.id});
 }
 async function operation(action:'load'|'logout'|'revoke'){
  const hadActiveSession=active.current!==null;
  if(action!=='load'&&active.current&&recoveryChoice(active.current.profile.id)!=='enabled'&&document.querySelector('.durable-composer[data-draft-state=dirty]')&&!window.confirm('Последние изменения ещё не подтверждены сервером. Завершить вход?'))return;
  if(action!=='load'&&active.current)forgetVolatile(active.current.profile.id);
  const epoch=++generation.current;pending.current?.abort();closeMail();
  const controller=new AbortController();pending.current=controller;const deadline=setTimeout(()=>controller.abort(),15000);
  setBusy(true);setNotice('');setNoticeTone('info');
  try{
   const url=action==='load'?'/auth/session':action==='logout'?'/auth/logout':'/auth/sessions/revoke-all';
   let response=await fetch(url,{method:action==='load'?'GET':'POST',credentials:'same-origin',cache:'no-store',signal:controller.signal,
    headers:action==='load'?{}:{'X-CSRF-Token':active.current?.csrf_token||''}});
   if(epoch!==generation.current)return;
   if(action==='load'&&response.status===401){
    const restore=async()=>{
     if(epoch!==generation.current)return;
     response=await fetch('/auth/session',{credentials:'same-origin',cache:'no-store',signal:controller.signal});
     if(response.status!==401)return;
    const admission=await fetch('/auth/admission',{credentials:'same-origin',cache:'no-store',signal:controller.signal});
    if(admission.ok){const boot=await admission.json();const restored=await fetch('/auth/renew',{method:'POST',credentials:'same-origin',signal:controller.signal,
     headers:{'Content-Type':'application/json','X-CSRF-Token':boot.csrf_token,'X-EM-Session':boot.session_id},body:JSON.stringify({mutation_id:crypto.randomUUID(),activity:document.visibilityState==='visible'})});
     if(restored.ok)response=await fetch('/auth/session',{credentials:'same-origin',cache:'no-store',signal:controller.signal});else response=restored;
    }else if(admission.status===503)response=admission;
    };
    if(navigator.locks)await navigator.locks.request('email-messenger-session-renewal',restore);else await restore();
   }

   if(epoch!==generation.current)return;
   if(!response.ok){
    setNoticeTone(response.status===503?'error':'warning');
    active.current=null;setSession(null);
    if(response.status===403){const body=await response.json();if(body.code==='fresh_mfa_required'){setNotice('Для этого действия подтвердите вход заново.');return;}}
    setNotice(response.status===503?'Сервис входа временно недоступен. Доступ закрыт до восстановления связи.':initialError.current==='registration_login_required'?'Профиль создан. Настройка факторов завершена: войдите с паролем и кодом MFA. Активация оператором не требуется.':initialError.current==='registration_capacity'?'Регистрация в этой закрытой среде временно ограничена. Обратитесь к владельцу среды.':initialError.current==='registration_signin_required'?'Настройка в Keycloak завершилась без входа. После регистрации активируйте профиль у локального оператора и войдите с MFA.':initialError.current==='development_activation_required'?'Профиль зарегистрирован. Адрес ещё не подтверждён: попросите локального оператора активировать профиль, затем войдите с MFA.':initialError.current==='device_limit'?'У профиля уже четыре зарегистрированных устройства. Отзовите одно с доверенного устройства.':initialError.current==='device_revoked'?'Доступ этого браузера отозван. Для новой регистрации снова пройдите MFA.':initialError.current==='device_registration_required'?'Для этого браузера нужно зарегистрировать устройство через MFA.':initialError.current==='fresh_mfa_required'?'Настройка факторов сохранена. Войдите заново для подтверждения MFA.':initialError.current==='identity_unavailable'?'Сервис входа временно недоступен. Попробуйте позже.':initialError.current?'Не удалось подтвердить безопасный вход. Повторите авторизацию.':action==='load'&&response.status===401&&!hadActiveSession?'':EXPIRED);initialError.current=null;return;
   }
   const data=await response.json();if(epoch!==generation.current)return;
   if(action==='load'){
    accept(data,epoch);
    if(initialError.current){setNotice('Новый вход не подтверждён. Отображается текущий профиль.');initialError.current=null;}
   }else{
    active.current=null;setSession(null);channel.current?.postMessage({type:'session-changed',session:null});
    setNoticeTone(data.provider_revocation_confirmed===false?'warning':'success');
    setNotice(action==='logout'?data.provider_revocation_confirmed===false?'Вы вышли из приложения. Завершение связанного доступа пока не подтверждено.':'Вы вышли из Куверта.':'Все сессии профиля отозваны.');
   }
  }catch{if(epoch===generation.current){setNoticeTone('error');active.current=null;setSession(null);setNotice('Не удалось подтвердить результат. Почтовый интерфейс закрыт; проверьте соединение и обновите состояние профиля.');}}
  finally{clearTimeout(deadline);if(epoch===generation.current)setBusy(false);}
 }
 useEffect(()=>{
  if(!session)return;const sid=session.session.id;
  const timer=setTimeout(()=>{if(active.current?.session.id===sid)endSession(EXPIRED);},Math.max(0,session.session.expires*1000-Date.now()));return()=>clearTimeout(timer);
 },[session]);
 useEffect(()=>{
  const controller=new AbortController();void fetch('/auth/options',{credentials:'same-origin',cache:'no-store',signal:controller.signal}).then(r=>r.ok?r.json():null).then(value=>{if(!controller.signal.aborted){setSupportsRemember(value?.remember_me===true);setNativeRemember(value?.native_remember===true);setDevelopment(value?.development===true);setSelfService(value?.self_service===true);setHasDevices(value?.trusted_devices===true);}}).catch(()=>{});return()=>controller.abort();
 },[]);
 useEffect(()=>{
  const activity=(event:Event)=>{if(event.isTrusted&&document.visibilityState==='visible')lastActivity.current=Date.now();};
  async function maintain(force=false):Promise<void>{
   const initial=active.current;
   if(renewalTask.current)return renewalTask.current;
   if(!initial?.session.renewal)return;
   if(document.visibilityState!=='visible'){if(force)throw new Error('Revalidation required');return;}
   const activity=Date.now()-lastActivity.current<=60000;
   if(!force&&(!activity||Date.now()<nextRenew.current))return;
   const epoch=generation.current;
   const run=async():Promise<void>=>{
    if(epoch!==generation.current)return;
    const controller=new AbortController(),deadline=setTimeout(()=>controller.abort(),15000);
    try{
     const mutation=crypto.randomUUID();const send=()=>fetch('/auth/renew',{method:'POST',credentials:'same-origin',signal:controller.signal,
      headers:{'Content-Type':'application/json','X-CSRF-Token':initial.csrf_token,'X-EM-Session':initial.session.id},body:JSON.stringify({mutation_id:mutation,activity})});
     let response:Response;try{response=await send();}catch{if(controller.signal.aborted)throw new Error('deadline');response=await send();}
     if(epoch!==generation.current)return;if(!response.ok)throw new Error('renewal');
     const current=await fetch('/auth/session',{credentials:'same-origin',cache:'no-store',signal:controller.signal});if(!current.ok)throw new Error('session');
     const data:ProfileSession=await current.json();if(epoch!==generation.current)return;
     if(data.session.id!==initial.session.id||data.profile.id!==initial.profile.id)throw new Error('changed');
     active.current=data;setSession(data);nextRenew.current=Date.now()+Math.max(1000,Math.min(60000,((data.session.credential_expires||data.session.expires)*1000-Date.now())/2));
    }catch{if(epoch===generation.current)endSession('Не удалось подтвердить вход. Подтверждённые черновики остаются на сервере. Проверьте соединение и обновите профиль.');}
    finally{clearTimeout(deadline);}
   };
   const execute=async():Promise<void>=>{
    // Await flattens the DOM declaration's nested Promise while preserving lock ownership.
    if(navigator.locks)await navigator.locks.request('email-messenger-session-renewal',run);
    else await run();
   };
   const task:Promise<void>=execute().finally(()=>{if(renewalTask.current===task)renewalTask.current=null;});renewalTask.current=task;return task;
  }
  preflight.current=async()=>{const value=active.current;if(value?.session.renewal&&(renewalTask.current||(value.session.credential_expires||0)*1000<=Date.now()+2000))await maintain(true);};
  for(const name of ['pointerdown','keydown','touchstart'])window.addEventListener(name,activity,{passive:true});
  const timer=setInterval(()=>void maintain(),1000);
  return()=>{clearInterval(timer);for(const name of ['pointerdown','keydown','touchstart'])window.removeEventListener(name,activity);};
 },[]);
 useEffect(()=>{
  try{channel.current=new BroadcastChannel('email-messenger-web-session');channel.current.onmessage=event=>{if(event.data?.type==='session-changed'&&event.data.session!==active.current?.session.id)endSession('Вход изменился в другой вкладке. Обновите состояние профиля.');};}catch{channel.current=null;}
  if(location.search||location.hash)history.replaceState(null,'','/');
  const resumed=(event:PageTransitionEvent)=>{if(event.persisted)void operation('load');};
  const visibility=()=>{if(channel.current)return;if(document.visibilityState==='hidden')endSession('Состояние профиля нужно проверить при возвращении.');else void operation('load');};
  const focused=()=>{if(!channel.current)void operation('load');};
  window.addEventListener('focus',focused);window.addEventListener('pageshow',resumed);document.addEventListener('visibilitychange',visibility);void operation('load');
  return()=>{window.removeEventListener('focus',focused);window.removeEventListener('pageshow',resumed);document.removeEventListener('visibilitychange',visibility);++generation.current;pending.current?.abort();mail.current?.dispose();channel.current?.close();channel.current=null;};
 },[]);
 const profileMenu = session ? <Menu compact label="Меню профиля" triggerText={session.profile.username?`${session.profile.username} ▾`:'Профиль ▾'}><button role="menuitem" onClick={()=>openSettings('profile')}>Мой профиль</button><button role="menuitem" onClick={()=>openSettings('accounts')}>Настройки</button><button role="menuitem" onClick={()=>openSettings('security')}>Безопасность</button>{hasDevices&&<button role="menuitem" onClick={()=>openSettings('devices')}>Устройства</button>}<button role="menuitem" onClick={()=>void operation('logout')}>Выйти</button></Menu>
    : null;
 return <div className={session?'web-product':'profile-shell'} aria-busy={busy}>
  <div className={session?'sr-only':'auth-appearance'}>{!session&&<ThemeButton/>}</div><header className={session?'web-profile-bar sr-only':'auth-heading'}><div>{!session&&<><Brand/><h1>Почта в формате переписки</h1><p>Войдите в профиль Куверта. Ваши подключения будут доступны после авторизации.</p></>}{session&&<span className="sr-only" aria-hidden="true" data-testid="profile-id">{session.profile.id}</span>}</div>
   {session?null:<div className="auth-entry">{supportsRemember&&!nativeRemember&&<label><input type="checkbox" checked={remember} onChange={event=>setRemember(event.target.checked)}/>Запомнить меня на этом устройстве</label>}<a className="ui-button primary-button" href={remember&&supportsRemember&&!nativeRemember?'/auth/login?remember=1':'/auth/login'}>{development?'Войти':'Войти через Keycloak'}</a>{hasDevices&&<a className="ui-button" aria-label="Зарегистрировать новый браузер" href="/auth/login?new_device=1">Новое устройство</a>}{development&&<><a className="ui-button" href="/auth/register">Создать аккаунт</a><a className="ui-button" href="/auth/recovery">Забыли пароль?</a><small>Вход защищён MFA. Без email восстановление по почте недоступно.</small><details className="auth-help"><summary>О настройке и восстановлении</summary><p>Настройте аутентификатор на телефоне. Email для восстановления необязателен. {selfService?'После настройки факторов войдите с MFA. Доступ разработчика не выдаётся.':'Для этой тестовой среды требуется однократная активация оператором.'}</p></details></>}<button className="ui-button" aria-label="Обновить профиль" onClick={()=>void operation('load')} disabled={busy}>Проверить вход</button></div>}</header>
   {busy&&<p className="web-notice" role="status">Проверяем сессию…</p>}{notice&&<Notification tone={noticeTone} title="Профиль">{notice}</Notification>}
   {session&&transport&&!busy&&<App key={`${session.profile.id}/${session.session.id}`} web={transport} profileMenu={profileMenu} identity={{deviceRequest:hasDevices?deviceBridge.current:undefined,deviceRevoked:()=>endSession('Это устройство отозвано. Войдите заново на доверенном устройстве.'),profileId:session.profile.id,status:session.profile.status,sessionId:session.session.id,expires:session.session.expires,remembered:session.session.remembered,reauth:session.session.remembered?'/auth/login?remember=1':'/auth/login',refresh:()=>void operation('load'),logout:()=>void operation('logout'),revoke:()=>void operation('revoke')}}/>}
 </div>;
}
