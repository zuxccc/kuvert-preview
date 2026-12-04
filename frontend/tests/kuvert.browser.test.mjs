// Real built React UI; isolated Chromium contexts and synthetic API fixtures only.
import {test} from 'node:test';
import assert from 'node:assert/strict';
import {mkdir} from 'node:fs/promises';
import {resolve} from 'node:path';
import {setup,saved,browser} from './m1.browser.test.mjs';

const options={timeout:30000};
async function scenario(action,settings={existing:true}) {
 const fixture=await setup(settings);
 try { await action(fixture); } finally { await fixture.context.close(); }
}
const textBox=page=>page.getByRole('textbox',{name:'Черновик сообщения'});

test('K2: theme change preserves mounted composer, acknowledged draft and active thread; reload remembers appearance',options,()=>scenario(async({page})=>{
 await textBox(page).fill('Сохранённый текст Куверта');await saved(page);
 const id=await page.locator('.durable-composer').getAttribute('data-draft-id');
 await page.evaluate(()=>window.kuvertEditor=document.querySelector('[aria-label="Черновик сообщения"]'));
 await page.getByRole('button',{name:'Включить тёмную тему'}).click();
 assert.equal(await page.locator('html').getAttribute('data-theme'),'dark');
 assert.equal(await page.evaluate(()=>window.kuvertEditor===document.querySelector('[aria-label="Черновик сообщения"]')),true);
 assert.equal(await page.locator('.durable-composer').getAttribute('data-draft-id'),id);
 assert.equal(await textBox(page).inputValue(),'Сохранённый текст Куверта');
 await page.reload();await page.getByRole('button',{name:/Обычный контакт/}).click();
 assert.equal(await page.locator('html').getAttribute('data-theme'),'dark');
 await page.waitForFunction(()=>document.querySelector('[aria-label="Черновик сообщения"]')?.value==='Сохранённый текст Куверта');
 assert.equal(await page.getByRole('combobox',{name:'Тема переписки'}).inputValue(),'thread-a');
}));

test('K2.3: rail is the single section switch and retains Inbox/Dialogs semantics',options,()=>scenario(async({page})=>{
 await textBox(page).fill('Сохранить перед переключением');await saved(page);
 const draft=await page.locator('.durable-composer').getAttribute('data-draft-id');
 await page.getByRole('navigation',{name:'Главная навигация'}).getByRole('button',{name:'Входящие',exact:true}).click();
 assert.equal(await page.locator('.durable-composer').getAttribute('data-draft-id'),draft,'clicking current section preserves conversation');
 await page.getByRole('button',{name:'Диалоги',exact:true}).click();
 assert.equal(await page.getByRole('button',{name:'Диалоги',exact:true}).getAttribute('aria-pressed'),'true');
 await page.getByRole('navigation',{name:'Главная навигация'}).getByRole('button',{name:'Входящие',exact:true}).click();
 assert.equal(await page.getByRole('navigation',{name:'Главная навигация'}).getByRole('button',{name:'Входящие',exact:true}).getAttribute('aria-pressed'),'true');
 await page.getByRole('button',{name:/Обычный контакт/}).click();
 await page.waitForFunction(()=>document.querySelector('[aria-label="Черновик сообщения"]')?.value==='Сохранить перед переключением');
 assert.equal(await page.getByRole('combobox',{name:'Раздел почты'}).count(),0);
 assert.equal(await page.locator('.section-tabs,.web-folders').count(),0);
 assert.equal(await page.getByRole('button',{name:'Доступ',exact:true}).count(),0);
 assert.equal(await page.locator('.unread-badge').count(),0);
 assert.equal(await page.getByRole('searchbox').count(),0);
}));

test('K2: appearance settings work locally, close on Escape and restore focus',options,()=>scenario(async({page})=>{
 await page.getByRole('button',{name:'Настройки',exact:true}).click();
 const dialog=page.getByRole('dialog',{name:'Настройки',exact:true});
 await dialog.getByRole('button',{name:'Внешний вид',exact:true}).click();
 await dialog.getByRole('radio',{name:'Тёмная',exact:true}).check();
 assert.equal(await page.locator('html').getAttribute('data-theme'),'dark');
 await page.keyboard.press('Escape');assert.equal(await page.getByRole('dialog').count(),0);
 assert.equal(await page.evaluate(()=>document.activeElement?.getAttribute('aria-label')),'Настройки');
}));

test('K2: failed or held chat loads keep navigation available without showing old content',options,()=>scenario(async({page,state})=>{
 let release;state.holdDetail=new Promise(resolve=>release=resolve);
 try{
  const rail=page.getByRole('navigation',{name:'Главная навигация'});
  await rail.getByRole('button',{name:'Диалоги',exact:true}).click();
  await rail.getByRole('button',{name:'Входящие',exact:true}).click();
  await page.getByRole('button',{name:/Обычный контакт/}).click();
  await page.getByRole('status').filter({hasText:'Загружаем письма'}).waitFor();
  assert.equal(await page.locator('.message').count(),0);
  assert.equal(await page.locator('.conversation .welcome').count(),0);
  assert.equal(await page.getByRole('button',{name:'Настройки',exact:true}).isEnabled(),true);
  release();await textBox(page).waitFor();
 }finally{release();}
}));

test('K2: narrow widths and reduced motion preserve accessible actions without horizontal page overflow',options,()=>scenario(async({page})=>{
 await page.emulateMedia({reducedMotion:'reduce'});
 for(const width of [375,768,1440]){
  await page.setViewportSize({width,height:900});
  assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1),true,`overflow ${width}`);
 }
 await page.setViewportSize({width:375,height:900});
 await page.getByRole('button',{name:'Вернуться к чатам',exact:true}).click();
 await page.getByRole('button',{name:'Включить тёмную тему'}).click();
 assert.equal(await page.locator('html').getAttribute('data-theme'),'dark');
}));

test('K2: real light/dark screenshots of synthetic conversation; no browser console errors',options,()=>scenario(async({page,context,state})=>{
 const errors=[];page.on('pageerror',error=>errors.push(error.message));
 const names=['Анна Соколова','Команда проекта','Михаил Петров','Студия Север','Поддержка'];
 state.aliasDetail.chat.title=names[0];
 state.aliasDetail.threads=[{id:'thread-a',subject:'Встреча в четверг'},{id:'thread-b',subject:'Материалы проекта'}];
 const message=(id,direction,body,date)=>({id,direction,body,date,subject:'Встреча в четверг',from:{name:direction==='incoming'?names[0]:'Вы',email:direction==='incoming'?'anna@example.test':'owner@example.test'},to:[{name:'',email:direction==='incoming'?'owner@example.test':'anna@example.test'}],cc:[],attachments:[],thread_id:'thread-a',message_id:`<${id}@example.test>`,in_reply_to:null,references:[],in_inbox:direction==='incoming',unread:false});
 state.aliasDetail.messages=[message('kuvert-one','incoming','Добрый день!\n\nПредлагаю встретиться в четверг в 11:00. Обсудим структуру проекта и договоримся о следующих шагах.\n\nКак вам это время?','2026-12-02T09:10:00Z'),message('kuvert-two','outgoing','Анна, здравствуйте! Четверг подходит. Подготовлю вопросы к встрече.','2026-12-02T09:16:00Z')];
 await context.route(/\/(?:api|mail)\/accounts\/[^/]+\/chats(?:\?.*)?$/,route=>route.fulfill({contentType:'application/json',body:JSON.stringify({chats:names.map((title,i)=>({...state.aliasDetail.chat,id:i?'contact-'+i:'personal-test',legacy_chat_ids:[i?'contact-'+i:'personal-test'],title,last_message:i?'Материалы и следующие шаги':'Встреча в четверг',last_activity:'2026-12-02T09:16:00Z',unread_count:23}))})}));
 await page.emulateMedia({reducedMotion:'reduce'});await page.setViewportSize({width:1440,height:960});await page.reload();
 await page.getByRole('button',{name:/Анна Соколова/}).click();
 await page.waitForFunction(()=>!document.querySelector('[aria-label="Черновик сообщения"]')?.readOnly);
 await textBox(page).fill('Отлично, до встречи в четверг!');await saved(page);
 const directory=resolve(process.env.KUVERT_SCREENSHOTS||'artifacts/kuvert');await mkdir(directory,{recursive:true});
 await page.getByRole('button',{name:/Команда проекта/}).hover();
 await page.screenshot({path:resolve(directory,'kuvert-light.png'),fullPage:true,animations:'disabled'});
 await page.getByRole('button',{name:'Включить тёмную тему'}).click();
 await page.getByRole('button',{name:/Команда проекта/}).hover();
 await page.screenshot({path:resolve(directory,'kuvert-dark.png'),fullPage:true,animations:'disabled'});
 await page.setViewportSize({width:820,height:900});await page.screenshot({path:resolve(directory,'kuvert-narrow.png'),fullPage:true,animations:'disabled'});await page.setViewportSize({width:1440,height:960});
 await page.getByRole('button',{name:'Настройки',exact:true}).click();await page.getByRole('button',{name:'Внешний вид',exact:true}).click();
 await page.screenshot({path:resolve(directory,'kuvert-settings.png'),fullPage:true,animations:'disabled'});
 assert.deepEqual(errors,[]);
},{existing:true,webReal:true}));

test('K2: Web login uses existing OIDC links and honest recovery copy',options,async()=>{
 const context=await browser.newContext();
 try {
  const {readFile}=await import('node:fs/promises');
  await context.route('http://localhost:9876/**',async route=>{
   const path=new URL(route.request().url()).pathname;
   if(path==='/auth/options')return route.fulfill({contentType:'application/json',body:JSON.stringify({development:true,self_service:true,native_remember:true,remember_me:true,trusted_devices:true})});
   if(path.startsWith('/auth/'))return route.fulfill({status:401,contentType:'application/json',body:'{}'});
   return route.fulfill({contentType:path.endsWith('.js')?'text/javascript':path.endsWith('.css')?'text/css':path.endsWith('.svg')?'image/svg+xml':'text/html',body:await readFile(resolve('dist',path==='/'?'web.html':path.slice(1)))});
  });
  const page=await context.newPage();await page.goto('http://localhost:9876/');
  await page.getByRole('link',{name:'Создать аккаунт',exact:true}).waitFor();
  assert.equal(await page.getByRole('link',{name:'Войти',exact:true}).getAttribute('href'),'/auth/login');
  assert.equal(await page.getByRole('link',{name:'Создать аккаунт',exact:true}).getAttribute('href'),'/auth/register');
  assert.equal(await page.locator('input[type=password]').count(),0);
  assert.equal(await page.getByText('Сессия истекла',{exact:false}).count(),0,'fresh unauthenticated visit must not claim an expired login');
  assert.equal(await page.getByRole('checkbox').count(),0); // native Remember Me, no duplicate prompt
  await page.getByRole('button',{name:'Включить тёмную тему'}).click();
  const colors=await page.locator('.profile-shell').evaluate(el=>({foreground:getComputedStyle(el).color,background:getComputedStyle(el).backgroundColor}));
  const luminance=color=>color.match(/[\d.]+/g).slice(0,3).map(Number).map(v=>{v/=255;return v<=.04045?v/12.92:((v+.055)/1.055)**2.4;}).reduce((sum,v,i)=>sum+v*[.2126,.7152,.0722][i],0);
  const a=luminance(colors.foreground),b=luminance(colors.background);
  assert((Math.max(a,b)+.05)/(Math.min(a,b)+.05)>=4.5,'login text must contrast with actual production CSS background');
  const directory=resolve(process.env.KUVERT_SCREENSHOTS||'artifacts/kuvert');await mkdir(directory,{recursive:true});
  await page.screenshot({path:resolve(directory,'kuvert-login.png'),fullPage:true,animations:'disabled'});
 } finally {await context.close();}
});

test('K2: Desktop entry requires a verified workspace generation and fails closed on IPC startup failure',options,async()=>{
 const context=await browser.newContext();
 try {
  const {readFile}=await import('node:fs/promises');
  await context.route('http://localhost:9876/**',async route=>{
   const path=new URL(route.request().url()).pathname;
   assert(!path.startsWith('/api/'),'Desktop must not fall back to HTTP');
   return route.fulfill({contentType:path.endsWith('.js')?'text/javascript':path.endsWith('.css')?'text/css':path.endsWith('.svg')?'image/svg+xml':'text/html',body:await readFile(resolve('dist',path==='/'?'desktop.html':path.slice(1)))});
  });
  await context.addInitScript(()=>{
   window.nativeCalls=[];
   window.__TAURI__={core:{invoke:async(command,args)=>{
    window.nativeCalls.push({command,args});
    if(args.path==='/identity/status')return {status:200,body:{profile:null,device_id:null,workspace_scope:'legacy-local',workspace_generation:7,workspace_ready:true,mode:'local',verified:false,secure_storage:false,can_bind_original:false,login_state:null,error:null}};
    if(args.workspaceGeneration!==7)throw new Error('generation not bound');
    if(args.path==='/session')return {status:200,body:{sending_enabled:false,secret_storage:'memory',providers:[],automatic_sent_accounts:[]}};
    if(args.path==='/accounts')return {status:200,body:{accounts:[]}};
    return {status:404,body:{}};
   }}};
  });
  const page=await context.newPage();await page.goto('http://localhost:9876/');
  await page.getByRole('button',{name:'Настройки',exact:true}).waitFor();
  assert.equal(await page.locator('.app-shell').count(),1);
  assert.equal(await page.evaluate(()=>window.nativeCalls.filter(c=>c.args.path==='/accounts').every(c=>c.args.workspaceGeneration===7)),true);
  await page.getByRole('button',{name:'Настройки',exact:true}).click();
  await page.getByRole('button',{name:'Внешний вид',exact:true}).click();await page.getByRole('radio',{name:'Тёмная',exact:true}).check();
  await page.keyboard.press('Escape');
  const directory=resolve(process.env.KUVERT_SCREENSHOTS||'artifacts/kuvert');await mkdir(directory,{recursive:true});
  await page.screenshot({path:resolve(directory,'kuvert-desktop.png'),fullPage:true,animations:'disabled'});
  await context.addInitScript(()=>{window.__TAURI__={core:{invoke:async()=>{throw new Error('synthetic private details');}}};});
  await page.reload();await page.getByRole('alert').filter({hasText:'Почтовый движок Desktop недоступен'}).waitFor();
  assert.equal(await page.locator('.app-shell').count(),0);
  assert.equal(await page.getByText('synthetic private details').count(),0);
 } finally {await context.close();}
});

test('K2.1: account controls align, composer actions are one compact toolbar, and roles meet contrast thresholds',options,()=>scenario(async({page})=>{
 await textBox(page).fill('Проверяем целостный composer');await saved(page);
 const bounds=await page.getByRole('combobox',{name:'Почтовый аккаунт',exact:true}).boundingBox();
 const add=await page.getByRole('button',{name:'Подключить аккаунт',exact:true}).boundingBox();
 assert(Math.abs(bounds.y-add.y)<=1);assert(Math.abs(bounds.height-add.height)<=1);
 assert.equal(await page.locator('.composer-toolbar').getByRole('button',{name:'Отправить сообщение',exact:true}).count(),1);
 assert.equal(await page.locator('.composer-toolbar').getByRole('button',{name:'Меню черновика',exact:true}).count(),1);
 assert.equal(await page.getByText('Email-цепочки этого контакта').count(),0);
 assert.equal(await page.getByText(/писем в представлении/).count(),0);
 const ratios=async()=>page.evaluate(()=>{
  const rgb=color=>color.match(/[\d.]+/g).slice(0,3).map(Number);
  const luminance=color=>rgb(color).map(v=>{v/=255;return v<=.04045?v/12.92:((v+.055)/1.055)**2.4;}).reduce((sum,v,i)=>sum+v*[.2126,.7152,.0722][i],0);
  const probe=document.createElement('span');document.body.append(probe);
  const color=token=>{probe.style.color=`var(${token})`;return getComputedStyle(probe).color;};
  const ratio=(a,b)=>{a=luminance(color(a));b=luminance(color(b));return(Math.max(a,b)+.05)/(Math.min(a,b)+.05);};
  const values={body:ratio('--ink','--panel'),secondary:ratio('--muted','--panel'),primary:ratio('--on-primary','--primary'),selected:ratio('--accent','--selected'),warning:ratio('--warning','--panel'),error:ratio('--danger','--panel'),control:ratio('--control-line','--panel')};probe.remove();return values;
 });
 for(const theme of ['light','dark']){
  if(theme==='dark')await page.getByRole('button',{name:'Включить тёмную тему'}).click();
  console.log('K21_CONTRAST',theme,JSON.stringify(await ratios()));
  for(const [role,ratio] of Object.entries(await ratios()))assert(ratio>=(role==='control'?3:4.5),`${theme} ${role} contrast ${ratio}`);
 }
}));

test('K2.1: real synthetic backend failure uses a persistent accessible notice without automatic send retry',options,()=>scenario(async({page,state})=>{
 state.offline=true;
 await page.getByRole('button',{name:'Обновить почту',exact:true}).click();
 const alert=page.locator('.system-notice.notice-error');await alert.waitFor();
 assert.equal(await alert.getAttribute('role'),'alert');
 assert.equal(await alert.locator('.notice-icon').count(),1);
 assert.equal(state.calls.filter(c=>c.path.endsWith('/send')).length,0);
 const directory=resolve(process.env.KUVERT_SCREENSHOTS||'artifacts/kuvert');await mkdir(directory,{recursive:true});
 await page.screenshot({path:resolve(directory,'kuvert-notice.png'),fullPage:true,animations:'disabled'});
 await page.getByRole('button',{name:'Закрыть сообщение об ошибке',exact:true}).click();
 assert.equal(await page.locator('.system-notice.notice-error').count(),0);
 state.offline=false;
}));

test('K2.2: component tokens, visible icons and keyboard focus preserve existing menu/dialog behavior',options,()=>scenario(async({page})=>{
 await textBox(page).fill('Проверка компонентов');await saved(page);
 assert.equal(await page.getByRole('group',{name:'Разделы почты',exact:true}).getByRole('button').count(),3);
 assert.equal(await page.getByRole('group',{name:'Сервисные действия',exact:true}).count(),1);
 const account=page.getByRole('combobox',{name:'Почтовый аккаунт',exact:true});
 const control=await account.evaluate(el=>({radius:getComputedStyle(el).borderTopLeftRadius,border:getComputedStyle(el).borderColor}));
 assert.equal(control.radius,'10px');
 await account.focus();
 assert.equal(await account.evaluate(el=>getComputedStyle(el).outlineWidth),'2px');
 const module=page.locator('.compose-module');
 assert.equal(await module.getByRole('textbox',{name:'Черновик сообщения'}).count(),1);
 assert.equal(await module.getByRole('combobox',{name:'Тема переписки'}).count(),1);
 const more=module.getByRole('button',{name:'Меню черновика',exact:true});
 assert.equal(await more.locator('svg').getAttribute('width'),'20');
 await more.click();await page.getByRole('menuitem',{name:'Удалить черновик'}).waitFor();await page.keyboard.press('Escape');
 assert.equal(await page.getByRole('menu').count(),0);assert(await more.evaluate(el=>el===document.activeElement));
 await page.getByRole('button',{name:'Настройки',exact:true}).click();
 const dialog=page.getByRole('dialog');
 assert.equal(await dialog.evaluate(el=>getComputedStyle(el).borderRadius),'14px');
 const close=dialog.getByRole('button',{name:'Закрыть настройки',exact:true});
 assert.equal(await close.locator('svg').getAttribute('width'),'20');
 await page.keyboard.press('Escape');assert.equal(await page.getByRole('dialog').count(),0);
}));

test('K2.3: dismissed account sync errors stay compact until a new sync failure, without retries',options,()=>scenario(async({page,context,state})=>{
 await context.route('**/api/accounts/*/sync',route=>route.fulfill({status:state.offline?503:200,contentType:'application/json',body:JSON.stringify(state.offline?{code:'offline'}:state.accounts.find(row=>route.request().url().includes(row.id)))}));
 state.accounts=state.accounts.map(row=>({...row,error:row.id==='synthetic-account'?'synthetic_provider_unavailable':'second_provider_unavailable'}));
 await page.reload();await page.getByRole('button',{name:/Обычный контакт/}).click();
 const banner=page.locator('.system-notice.notice-error');await banner.waitFor();
 await page.getByRole('button',{name:'Закрыть сообщение об ошибке',exact:true}).click();
 assert.equal(await banner.count(),0);assert(await page.locator('.connection-status').isVisible());
 await page.getByRole('button',{name:'Включить тёмную тему'}).click();
 await page.getByRole('navigation',{name:'Главная навигация'}).getByRole('button',{name:'Входящие',exact:true}).click();
 assert.equal(await banner.count(),0);
 await page.getByRole('combobox',{name:'Почтовый аккаунт',exact:true}).selectOption('second-account');
 await page.getByRole('button',{name:/Обычный контакт/}).waitFor();
 await banner.waitFor();assert.equal(await banner.getByText('synthetic_provider_unavailable',{exact:false}).count(),0,'errors must not cross accounts');
 await page.getByRole('button',{name:'Закрыть сообщение об ошибке',exact:true}).click();
 await page.getByRole('combobox',{name:'Почтовый аккаунт',exact:true}).selectOption('synthetic-account');
 await page.getByRole('button',{name:/Обычный контакт/}).click();assert.equal(await banner.count(),0);
 state.offline=true;await page.getByRole('button',{name:'Обновить почту',exact:true}).click();await banner.waitFor();
 await page.getByRole('button',{name:'Закрыть сообщение об ошибке',exact:true}).click();
 assert.equal(await banner.count(),0);assert(await page.locator('.connection-status').isVisible());
 const directory=resolve(process.env.KUVERT_SCREENSHOTS||'artifacts/kuvert');await mkdir(directory,{recursive:true});
 await page.screenshot({path:resolve(directory,'kuvert-connection-status.png'),fullPage:true,animations:'disabled'});
 assert.equal(state.calls.filter(c=>c.path.endsWith('/send')).length,0);
 state.offline=false;state.accounts=state.accounts.map(row=>({...row,error:null}));
 await page.getByRole('button',{name:'Обновить почту',exact:true}).click();
 await page.waitForFunction(()=>!document.querySelector('.connection-status'));
 assert.equal(await banner.count(),0);
}));

test('K2.3: normal, hovered and selected rows differ in both themes and keyboard selection stays visible',options,()=>scenario(async({page,context,state})=>{
 await context.route(/\/api\/accounts\/[^/]+\/chats(?:\?.*)?$/,route=>route.fulfill({contentType:'application/json',body:JSON.stringify({chats:[{...state.aliasDetail.chat,title:'Выбранный контакт'},{...state.aliasDetail.chat,id:'other-chat',legacy_chat_ids:['other-chat'],title:'Другой контакт'}]})}));
 await page.reload();const selected=page.getByRole('button',{name:/Выбранный контакт/}),other=page.getByRole('button',{name:/Другой контакт/});
 await selected.click();await textBox(page).waitFor();
 for(const theme of ['light','dark']){
  if(theme==='dark')await page.getByRole('button',{name:'Включить тёмную тему'}).click();
  await page.locator('.conversation-header').hover();
  await other.evaluate(async el=>{getComputedStyle(el).backgroundColor;await Promise.all(el.getAnimations().map(a=>a.finished));});
  const normal=await other.evaluate(el=>getComputedStyle(el).backgroundColor);
  await selected.evaluate(async el=>{getComputedStyle(el).backgroundColor;await Promise.all(el.getAnimations().map(a=>a.finished));});
  const active=await selected.evaluate(el=>getComputedStyle(el).backgroundColor);
  await other.hover();await other.evaluate(async el=>{getComputedStyle(el).backgroundColor;await Promise.all(el.getAnimations().map(a=>a.finished));});const hover=await other.evaluate(el=>getComputedStyle(el).backgroundColor);
  assert.notEqual(normal,hover);assert.notEqual(hover,active);assert.notEqual(normal,active);
  assert.equal(await selected.evaluate(el=>getComputedStyle(el).backgroundColor),active);
  assert.equal(await selected.getAttribute('aria-current'),'true');
  assert.notEqual(await selected.evaluate(el=>getComputedStyle(el).boxShadow),'none');
  await page.keyboard.press('Tab');await selected.focus();
  assert.equal(await selected.evaluate(el=>getComputedStyle(el).outlineWidth),'2px');
 }
}));

test('K2.3: destructive security actions have readable states and require confirmation before existing revoke',options,()=>scenario(async({page,context})=>{
 page.removeAllListeners('dialog');
 let revokes=0;await context.route('**/auth/sessions/revoke-all',route=>{revokes++;return route.fulfill({contentType:'application/json',body:JSON.stringify({revoked:true,provider_revocation_confirmed:true})});});
 await page.getByRole('button',{name:'Настройки',exact:true}).click();await page.getByRole('button',{name:'Безопасность',exact:true}).click();
 const action=page.getByRole('button',{name:'Отозвать все мои сессии',exact:true});
 const contrast=async(disabled=false)=>action.evaluate((el,disabled)=>{
  const probe=disabled?el.cloneNode(true):el;if(disabled){probe.disabled=true;el.parentElement.append(probe);}
  const style=getComputedStyle(probe);
  const lum=color=>color.match(/[\d.]+/g).slice(0,3).map(Number).map(v=>{v/=255;return v<=.04045?v/12.92:((v+.055)/1.055)**2.4;}).reduce((s,v,i)=>s+v*[.2126,.7152,.0722][i],0);
  const a=lum(style.color),b=lum(style.backgroundColor),ratio=(Math.max(a,b)+.05)/(Math.min(a,b)+.05);if(disabled)probe.remove();return ratio;
 },disabled);
 const directory=resolve(process.env.KUVERT_SCREENSHOTS||'artifacts/kuvert');await mkdir(directory,{recursive:true});
 for(const theme of ['light','dark']){
  if(theme==='dark'){await page.keyboard.press('Escape');await page.getByRole('button',{name:'Включить тёмную тему'}).click();await page.getByRole('button',{name:'Настройки',exact:true}).click();}
  await page.getByRole('heading',{name:'Активные сессии',exact:true}).hover();assert(await contrast()>=4.5);
  await action.hover();assert(await contrast()>=4.5);assert(await contrast(true)>=4.5);
  await page.keyboard.press('Tab');await action.focus();assert.equal(await action.evaluate(el=>getComputedStyle(el).outlineWidth),'2px');
  await page.screenshot({path:resolve(directory,`kuvert-security-${theme}.png`),fullPage:true,animations:'disabled'});
 }
 page.once('dialog',dialog=>dialog.dismiss());await action.click();assert.equal(revokes,0);
 assert(await page.getByRole('dialog',{name:'Настройки',exact:true}).isVisible());
 page.once('dialog',dialog=>dialog.accept());await action.click();
 await page.getByRole('link',{name:/^Войти(?: через Keycloak)?$/}).waitFor();assert.equal(revokes,1);assert.equal(await page.locator('.app-shell').count(),0);
},{existing:true,webReal:true}));

test('K2.3: late account error from the same failed sync cannot reopen a dismissed banner',options,()=>scenario(async({page,context,state})=>{
 let release,started;const held=new Promise(resolve=>release=resolve),waiting=new Promise(resolve=>started=resolve);
 await context.route('http://localhost:9876/api/accounts',async route=>{
  started();await held;
  await route.fulfill({contentType:'application/json',body:JSON.stringify({accounts:state.accounts.map(row=>({...row,error:row.id==='synthetic-account'?'late_provider_error':null}))})});
 });
 try{
  state.offline=true;await page.getByRole('button',{name:'Обновить почту',exact:true}).click();await waiting;
  await page.getByRole('button',{name:'Закрыть сообщение об ошибке',exact:true}).click();
  const loaded=page.waitForResponse(r=>new URL(r.url()).pathname==='/api/accounts');release();await loaded;
  await page.waitForFunction(()=>!document.querySelector('[aria-label="Обновить почту"]')?.disabled);
  assert.equal(await page.locator('.system-notice.notice-error').count(),0);
  assert(await page.locator('.connection-status').isVisible());
 }finally{release();state.offline=false;}
}));


test('K4a: security renders neutral unknown session dates and a real supplied date, never epoch fallback',options,()=>scenario(async({page,context})=>{
 const values=[0,1,null,undefined,'bad',Date.UTC(2026,11,2,9)/1000];
 await context.route('**/auth/sessions',route=>route.fulfill({contentType:'application/json',body:JSON.stringify({sessions:values.map((created,i)=>({id:'session-'+i,current:i===0,created,expires:Date.now()/1000+3600}))})}));
 await page.getByRole('button',{name:'Настройки',exact:true}).click();await page.getByRole('button',{name:'Безопасность',exact:true}).click();
 const dialog=page.getByRole('dialog',{name:'Настройки',exact:true});
 await dialog.getByText('Дата входа недоступна',{exact:false}).first().waitFor();
 assert.equal(await dialog.getByText('Дата входа недоступна',{exact:false}).count(),5);
 assert.equal(await dialog.getByText('1970',{exact:false}).count(),0);
 assert.equal(await dialog.getByText('2026',{exact:false}).count(),1);
},{existing:true,webReal:true}));
