import {accountAccess} from './navigation.cjs';
// Real shared React DOM, synthetic HTTP; no IdP, DNS, mailboxes or credentials are accessed.
import {test,after} from 'node:test';
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {resolve} from 'node:path';
import {chromium} from 'playwright';
const browser=await chromium.launch({headless:true,...(process.env.KUVERT_BROWSER_CHANNEL?{channel:process.env.KUVERT_BROWSER_CHANNEL}:{})});after(()=>browser.close());
const origin='http://localhost:9876';
async function setup(network=true){
 const context=await browser.newContext();const state={accounts:[],read:false,epoch:0,synced:false,folders:0,requests:[],secret:null};
 const account={id:'account-a',workspace_id:'workspace-a',email:'owner@example.test',provider:'yandex',credential_available:true,status:'stored',last_sync:null,error:null,coverage:'partial',freshness:'stale',limit:50};
 const grants=()=>['interactive_read','mail_send','sent_persistence','background_detection','push_notifications','settings_sync','draft_sync'].map(purpose=>({purpose,enabled:purpose==='interactive_read'&&state.read,epoch:state.epoch}));
 const chat={id:'contact-a',title:'Friend',kind:'personal',participants:['friend@example.test'],addresses:['friend@example.test'],last_message:'Содержимое',last_activity:'2026-11-24T10:00:00Z',unread_count:2};
 const messages=[1,2].map(i=>({id:'m'+i,direction:'incoming',subject:'Topic '+i,body:i===1?'<script>window.mailXss=true</script>':'Содержимое второго письма',date:'2026-11-24T10:00:00Z',from:{email:'friend@example.test',name:'Friend'},to:[{email:'owner@example.test',name:''}],cc:[],attachments:[],thread_id:'t'+i,message_id:'<'+i+'@example.test>',in_reply_to:null,references:[],in_inbox:true,unread:true}));
 const json=(route,data,status=200)=>route.fulfill({status,contentType:'application/json',body:JSON.stringify(data)});
 await context.route(origin+'/**',async route=>{
  const path=new URL(route.request().url()).pathname,method=route.request().method();state.requests.push({path,method});
  if(path==='/auth/options')return json(route,{remember_me:false});
  if(path==='/auth/session')return json(route,{profile:{id:'owner-a',status:'active',created:1},session:{id:'family-a',assurance:'mfa',expires:Date.now()/1000+3600},csrf_token:'fixture-csrf'});
  if(path==='/mail/capabilities')return json(route,{synthetic_accounts:false,read_only:true,real_read_accounts:true,network_authorized:network});
  if(path==='/mail/accounts'&&method==='GET')return json(route,{accounts:state.accounts});
  if(path==='/mail/accounts'&&method==='POST'){
   const body=route.request().postDataJSON();assert.equal(body.server_read_consent,true);assert.equal(body.password,'synthetic-only');state.secret=body.password;state.accounts=[account];return json(route,account,201);
  }
  if(path.endsWith('/permissions')&&method==='GET')return json(route,{permissions:grants()});
  if(path.endsWith('/permissions/interactive_read')){const body=route.request().postDataJSON();assert.equal(body.expected_epoch,state.epoch);state.read=body.enabled;state.epoch++;return json(route,{permissions:grants()});}
  if(path.endsWith('/credentials')&&method==='DELETE'){state.secret=null;state.read=false;state.epoch++;return json(route,{revoked:true});}
  if(path.endsWith('/folders')){assert(state.read);state.folders++;return json(route,{folders:[{name:'INBOX',role:'inbox'},{name:'Sent',role:'sent'}]});}
  if(path.endsWith('/sync')){assert(state.read);state.synced=true;return json(route,account);}
  if(path.endsWith('/chats'))return json(route,{chats:state.synced?[chat]:[]});
  if(path.endsWith('/chats/contact-a'))return json(route,{chat,messages,threads:[{id:'t1',subject:'Topic 1'},{id:'t2',subject:'Topic 2'}],active_thread_id:'t1',coverage:'partial'});
  if(path.startsWith('/mail/'))return json(route,{code:'resource_not_found'},404);
  const file=path==='/'?'web.html':path.slice(1);return route.fulfill({contentType:file.endsWith('.js')?'text/javascript':file.endsWith('.css')?'text/css':'text/html',body:await readFile(resolve('dist',file))});
 });
 const page=await context.newPage();await page.goto(origin);await page.getByTestId('profile-id').waitFor();return {context,page,state};
}

test('real-read connect requires consent, clears password, starts with disabled grants',{timeout:15000},async()=>{
 const {context,page,state}=await setup();try{
  await page.getByRole('button',{name:'Подключить аккаунт',exact:true}).click();
  await page.getByRole('textbox',{name:'Почтовый адрес',exact:true}).fill('owner@example.test');await page.getByLabel('Пароль приложения',{exact:true}).fill('synthetic-only');
  assert(await page.getByRole('button',{name:'Сохранить подключение',exact:true}).isDisabled());await page.getByRole('checkbox',{name:'Разрешаю серверное чтение почты',exact:true}).check();
  await page.getByRole('button',{name:'Сохранить подключение',exact:true}).click();await page.getByRole('dialog').waitFor({state:'hidden'});
  assert.equal(await page.locator('input[type=password]').count(),0);assert.equal(state.read,false);assert.equal(state.folders,0);
  assert(await page.getByRole('button',{name:'Новая переписка',exact:true}).isDisabled());assert.equal(await page.locator('textarea').count(),0);
  await accountAccess(page);await page.getByRole('checkbox',{name:'Чтение и обновление почты',exact:true}).waitFor();
  assert.equal(await page.getByRole('checkbox',{name:'Чтение и обновление почты',exact:true}).isChecked(),false);
  assert(await page.getByRole('checkbox',{name:'Отправка — выключена до N2-C2',exact:true}).isDisabled());
  const changed=page.waitForResponse(r=>r.url().endsWith('/permissions/interactive_read'));await page.getByRole('checkbox',{name:'Чтение и обновление почты',exact:true}).click();await changed;await page.getByRole('button',{name:'Готово',exact:true}).click();
  assert.equal(state.folders,0);assert(!state.requests.some(r=>r.path.endsWith('/sync')));
  await page.getByRole('button',{name:'Обновить почту',exact:true}).click();await page.locator('.chat-row').first().click();await page.locator('.message').first().waitFor();assert.equal(await page.locator('.message').count(),2);
  assert.equal(new Set(await page.locator('.message').evaluateAll(rows=>rows.map(x=>x.dataset.threadId))).size,2);assert.equal(await page.evaluate(()=>window.mailXss),undefined);
  assert.equal(await page.locator('textarea').count(),0);assert(await page.getByRole('button',{name:'Ответить',exact:true}).first().isDisabled());
  await accountAccess(page);await page.getByRole('button',{name:'Общие',exact:true}).click();
  await page.getByText('Папки сервера · сведения',{exact:true}).click();
  await page.getByText('INBOX',{exact:true}).waitFor();assert.equal(state.folders,1);
  const refreshed=page.waitForResponse(r=>r.url().endsWith('/folders'));await page.getByRole('button',{name:'Обновить папки',exact:true}).click();
  await refreshed;assert.equal(state.folders,2);
  await page.getByRole('button',{name:'Закрыть управление аккаунтом',exact:true}).click();
  assert.equal(await page.evaluate(()=>sessionStorage.length),0);assert(await page.evaluate(()=>Object.keys(localStorage).every(k=>k.startsWith('email-messenger-web-active-account:')||k.startsWith('email-messenger-section:'))));assert.equal((await page.evaluate(()=>indexedDB.databases())).length,0);
  await accountAccess(page);await page.getByRole('button',{name:'Управление',exact:true}).click();page.once('dialog',dialog=>dialog.accept());await page.getByRole('button',{name:'Отозвать почтовый доступ',exact:true}).click();await page.getByRole('status').filter({hasText:'Доступ отозван.'}).waitFor();assert.equal(state.secret,null);assert.equal(state.read,false);
  assert.equal(await page.locator('.message').count(),0);assert(!state.requests.some(r=>r.path.includes('/send')||r.path.includes('/jobs/')));
 }finally{await context.close();}
});

test('network-off QA never accepts a provider password',{timeout:15000},async()=>{
 const {context,page,state}=await setup(false);try{
  await page.getByRole('button',{name:'Подключить аккаунт',exact:true}).click();await page.getByRole('status').filter({hasText:'Почтовая сеть выключена'}).waitFor();
  assert(await page.getByLabel('Пароль приложения',{exact:true}).isDisabled());assert(await page.getByRole('button',{name:'Сохранить подключение',exact:true}).isDisabled());
  assert(!state.requests.some(r=>r.path==='/mail/accounts'&&r.method==='POST'));
 }finally{await context.close();}
});
