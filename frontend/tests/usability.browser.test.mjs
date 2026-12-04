// Real shared UI/IndexedDB/DOM, synthetic route fixtures from the unchanged M1 acceptance cases.
import {test} from 'node:test';
import assert from 'node:assert/strict';
import {firefox} from 'playwright';
import {setup,saved} from './m1.browser.test.mjs';
import {recovery} from './navigation.cjs';
const until=(p,fn,arg)=>p.waitForFunction(fn,arg,{polling:25});

test('USABILITY: clearing a saved chat draft tombstones it and preserves selected thread',async()=>{
 const{page,context,state}=await setup({existing:true});try{
  await page.getByRole('combobox',{name:'Тема переписки'}).selectOption('thread-b');await page.getByRole('textbox',{name:'Черновик сообщения'}).fill('Удаляем только текст');await saved(page);const id=await page.locator('.durable-composer').getAttribute('data-draft-id');const deleted=page.waitForResponse(r=>r.request().method()==='DELETE'&&r.url().includes('/drafts/'+id));await page.getByRole('textbox',{name:'Черновик сообщения'}).fill('');assert.equal((await deleted).status(),200);await until(page,old=>document.querySelector('.durable-composer')?.dataset.draftId!==old,id);assert.equal(state.drafts.get(id).completed,2);assert.equal(state.aliasDetail.active_thread_id,'thread-b');assert.equal(await page.getByRole('combobox',{name:'Тема переписки'}).inputValue(),'thread-b');await page.reload();await page.getByRole('button',{name:/Обычный контакт/}).click();assert.equal(await page.getByRole('combobox',{name:'Тема переписки'}).inputValue(),'thread-b');assert.equal(await page.getByRole('textbox',{name:'Черновик сообщения'}).inputValue(),'');
 }finally{await context.close();}
});

test('USABILITY: recipient or subject retains a new draft; all cleared fields remove it automatically',async()=>{
 const{page,context,state}=await setup();try{
  await page.getByRole('textbox',{name:'Получатель',exact:true}).fill('recipient@example.test');await page.getByRole('textbox',{name:'Тема письма'}).fill('Важная тема');await page.getByRole('textbox',{name:'Черновик сообщения'}).fill('Текст');await saved(page);const id=await page.locator('.durable-composer').getAttribute('data-draft-id');await page.getByRole('textbox',{name:'Черновик сообщения'}).fill('');await until(page,id=>document.querySelector('.durable-composer')?.dataset.draftId===id&&document.querySelector('.durable-composer')?.dataset.draftRevision==='2',id);assert.equal(state.tombstones.size,0);await page.getByRole('textbox',{name:'Получатель',exact:true}).fill('');await page.getByRole('textbox',{name:'Тема письма'}).fill('');await until(page,old=>document.querySelector('.durable-composer')?.dataset.draftId!==old,id);assert.equal(state.drafts.get(id).completed,2);
 }finally{await context.close();}
});

test('USABILITY: automatic empty cleanup cannot overwrite a newer acknowledged tab revision',async()=>{
 const{page,context,state}=await setup({existing:true});try{
  await page.getByRole('textbox',{name:'Черновик сообщения'}).fill('Первая версия');await saved(page);const id=await page.locator('.durable-composer').getAttribute('data-draft-id');const tab=await context.newPage();await tab.goto('http://localhost:9876/#token=synthetic-session');await tab.getByRole('button',{name:/Обычный контакт/}).click();await tab.getByRole('textbox',{name:'Черновик сообщения'}).fill('Новая версия другой вкладки');await saved(tab);await page.getByRole('textbox',{name:'Черновик сообщения'}).fill('');await page.getByRole('alert').filter({hasText:/изменён/}).waitFor();assert.equal(state.drafts.get(id).content.body,'Новая версия другой вкладки');assert.equal(state.drafts.get(id).completed,0);
 }finally{await context.close();}
});

test('USABILITY: automatic deletion preserves dirty peer text and its local recovery snapshot',async()=>{
 const{page,context,state}=await setup({existing:true});let release;try{
  await page.getByRole('textbox',{name:'Черновик сообщения'}).fill('Общая версия');await saved(page);const id=await page.locator('.durable-composer').getAttribute('data-draft-id');const tab=await context.newPage();await tab.goto('http://localhost:9876/#token=synthetic-session');await tab.getByRole('button',{name:/Обычный контакт/}).click();state.delayedBody='Неподтверждённый текст другой вкладки';state.holdSave=new Promise(r=>release=r);const held=tab.waitForRequest(r=>r.method()==='PUT'&&r.postDataJSON().content?.body===state.delayedBody);await tab.getByRole('textbox',{name:'Черновик сообщения'}).fill(state.delayedBody);await held;await page.getByRole('textbox',{name:'Черновик сообщения'}).fill('');await until(page,old=>document.querySelector('.durable-composer')?.dataset.draftId!==old,id);assert.equal(await tab.getByRole('textbox',{name:'Черновик сообщения'}).inputValue(),state.delayedBody);const bodies=await tab.evaluate(async()=>{const db=await new Promise((yes,no)=>{const r=indexedDB.open('email-messenger-draft-recovery',2);r.onsuccess=()=>yes(r.result);r.onerror=no;});try{return await new Promise((yes,no)=>{const tx=db.transaction('edits');const r=tx.objectStore('edits').getAll();r.onsuccess=()=>yes(r.result.map(x=>x.content.body));r.onerror=no;});}finally{db.close();}});assert(bodies.includes(state.delayedBody));release();
 }finally{release?.();await context.close();}
});

test('USABILITY: recovery opt-out allows compose and never writes mail content to IndexedDB',async()=>{
 const{page,context,state}=await setup({webReal:true,noRecovery:true});try{
  await recovery(page,false);await page.getByRole('textbox',{name:'Получатель',exact:true}).fill('no-buffer@example.test');await page.getByRole('textbox',{name:'Черновик сообщения'}).fill('Этот текст только в серверном черновике');await saved(page);const values=await page.evaluate(async()=>{const databases=await indexedDB.databases(),all=[];for(const info of databases){const db=await new Promise((yes,no)=>{const r=indexedDB.open(info.name);r.onsuccess=()=>yes(r.result);r.onerror=no;});if(db.objectStoreNames.contains('edits'))await new Promise((yes,no)=>{const r=db.transaction('edits').objectStore('edits').getAll();r.onsuccess=()=>{all.push(...r.result);yes();};r.onerror=no;});db.close();}return all;});assert.equal(values.length,0);assert.equal([...state.drafts.values()][0].content.body,'Этот текст только в серверном черновике');await page.reload();assert.equal(await page.getByText('Настроить восстановление текста в этом браузере',{exact:true}).count(),0);
 }finally{await context.close();}
});

test('USABILITY: no-recovery uncertain send persists only immutable operation metadata, no automatic duplicate',async()=>{
 const{page,context,state}=await setup({webReal:true,noRecovery:true});try{
  await recovery(page,false);state.outcome='uncertain';await page.getByRole('textbox',{name:'Получатель',exact:true}).fill('unknown@example.test');await page.getByRole('textbox',{name:'Черновик сообщения'}).fill('Не хранить эту фразу в локальном журнале');await saved(page);await page.getByRole('button',{name:'Отправить сообщение'}).click();await page.getByRole('alert').filter({hasText:'Не удалось подтвердить отправку'}).waitFor();const rows=await page.evaluate(async()=>{const name=(await indexedDB.databases()).find(d=>d.name.startsWith('email-messenger-web-operations:')).name;const db=await new Promise((yes,no)=>{const r=indexedDB.open(name);r.onsuccess=()=>yes(r.result);r.onerror=no;});try{return await new Promise((yes,no)=>{const r=db.transaction('edits').objectStore('edits').getAll();r.onsuccess=()=>yes(r.result);r.onerror=no;});}finally{db.close();}});assert(rows[0].request);assert.equal(rows[0].content.body,'');assert.equal(rows[0].content.recipient_text,'');await page.reload();await page.getByRole('button',{name:'Черновики',exact:true}).click();await page.locator('.draft-list button').filter({hasText:'unknown@example.test'}).click();await page.getByRole('button',{name:'Восстановить локальные изменения'}).first().click();assert.equal(await page.getByRole('textbox',{name:'Черновик сообщения'}).inputValue(),'Не хранить эту фразу в локальном журнале');assert.equal(await page.getByRole('button',{name:'Отправить сообщение'}).isDisabled(),true);assert.equal(state.calls.filter(c=>c.method==='POST'&&c.path.endsWith('/send')).length,1);
 }finally{await context.close();}
});

test('USABILITY: profile settings/backdrop/Escape and focus are consistent',async()=>{
 const{page,context}=await setup({webReal:true,noRecovery:true});try{
  await page.getByRole('button',{name:'Меню профиля'}).click();await page.getByRole('menuitem',{name:'Безопасность',exact:true}).press('Enter');await page.getByRole('heading',{name:'Активные сессии'}).waitFor();await page.getByRole('button',{name:'Данные и восстановление',exact:true}).click();await page.getByRole('heading',{name:'Данные и восстановление'}).waitFor();await page.keyboard.press('Escape');assert.equal(await page.getByRole('dialog').count(),0);await page.getByRole('button',{name:'Настройки',exact:true}).click();await page.locator('.modal-backdrop').click({position:{x:5,y:5}});assert.equal(await page.getByRole('dialog').count(),0);assert.equal(await page.getByRole('button',{name:'Отозвать все мои сессии'}).count(),0);
 }finally{await context.close();}
});

test('USABILITY Firefox: empty cleanup and contextual selection work in a clean browser',async()=>{
 const ff=await firefox.launch({headless:true});const{page,context}=await setup({browser:ff,existing:true});const errors=[];page.on('pageerror',e=>errors.push(e.name));try{
  await page.getByRole('textbox',{name:'Черновик сообщения'}).fill('Firefox draft');await saved(page);const id=await page.locator('.durable-composer').getAttribute('data-draft-id');await page.getByRole('textbox',{name:'Черновик сообщения'}).fill('');await until(page,old=>document.querySelector('.durable-composer')?.dataset.draftId!==old,id);await page.getByRole('combobox',{name:'Тема переписки'}).selectOption('thread-b');assert.equal(await page.getByRole('combobox',{name:'Тема переписки'}).inputValue(),'thread-b');assert.deepEqual(errors,[]);
 }finally{await context.close();await ff.close();}
});

test('USABILITY: two message menus share one anchored popup, keyboard and focus contract',async()=>{
 const{page,context,state}=await setup({existing:true});try{
  const message=i=>({id:'menu-'+i,direction:'incoming',subject:'Тема '+i,body:'Безопасный текст '+i,date:'2026-11-25T10:00:00Z',from:{email:'friend@example.test',name:'Собеседник'},to:[{email:'owner@example.test',name:''}],cc:[],attachments:[],thread_id:'thread-a',message_id:`<menu-${i}@example.test>`,in_reply_to:null,references:[],in_inbox:true,unread:false});state.aliasDetail.messages=[message(1),message(2)];await page.reload();await page.getByRole('button',{name:/Обычный контакт/}).click();const buttons=page.getByRole('button',{name:'Сведения о письме',exact:true});await buttons.first().click();const anchor=await buttons.first().boundingBox(),popup=await page.getByRole('menu').boundingBox();assert(Math.abs(popup.y-anchor.y)<100);await buttons.last().click();assert.equal(await page.getByRole('menu').count(),1);await page.keyboard.press('ArrowDown');await page.keyboard.press('Escape');assert.equal(await page.getByRole('menu').count(),0);assert.equal(await buttons.last().evaluate(el=>el===document.activeElement),true);await buttons.first().click();await page.locator('.conversation-header').click();assert.equal(await page.getByRole('menu').count(),0);await page.setViewportSize({width:900,height:650});await buttons.first().click();await page.getByRole('menuitem',{name:'Сведения о письме'}).click();await page.getByRole('dialog').waitFor();for(let i=0;i<8;i++)await page.keyboard.press('Tab');assert.equal(await page.getByRole('dialog').evaluate(el=>el.contains(document.activeElement)),true);await page.keyboard.press('Escape');assert.equal(await buttons.first().evaluate(el=>el===document.activeElement),true);
 }finally{await context.close();}
});
