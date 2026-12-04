// Reproducible Web-only screenshots. Synthetic routes, contacts, mail and browser contexts.
import {test} from 'node:test';
import assert from 'node:assert/strict';
import {mkdir,readFile} from 'node:fs/promises';
import {resolve} from 'node:path';
import {setup,saved,browser} from './m1.browser.test.mjs';
const options={timeout:30000};
async function scenario(action,scale=1){
 const f=await setup({existing:true,webReal:true,browser:{newContext:()=>browser.newContext({deviceScaleFactor:scale,viewport:{width:Math.floor(1440/scale),height:Math.floor(900/scale)}})}});
 try{f.page.setDefaultTimeout(5000);await action(f);}finally{await f.context.close();}
}
for(const scale of [1,1.25,1.5])test(`K3.1.4 toolbar and composer fit zoom-equivalent viewport at ${scale*100}%`,options,()=>scenario(async({page})=>{
 const toolbar=await page.locator('.history-toolbar').boundingBox();
 for(const button of await page.locator('.view-switch button').all()){
  const box=await button.boundingBox();assert(box.y>=toolbar.y&&box.y+box.height<=toolbar.y+toolbar.height,`tab ${JSON.stringify(box)} outside toolbar ${JSON.stringify(toolbar)}`);
 }
 const pill=await page.locator('.compose-module .composer').boundingBox();
 const area=await page.locator('.composer-area').boundingBox();
 const gap=area.y+area.height-pill.y-pill.height;assert(gap>=12&&gap<=18,`bottom gap ${gap}`);
 assert.equal(await page.getByText('Частичная история',{exact:true}).count(),0);
 assert.equal(await page.evaluate(()=>document.documentElement.scrollHeight<=innerHeight+1&&document.documentElement.scrollWidth<=innerWidth+1),true);
},scale));

test('K3.1.4 reproducible Web light/dark/mobile and MIME-CID HTML screenshots with fictional contacts',options,()=>scenario(async({page,state,context})=>{
 const dir=resolve(process.env.KUVERT_SCREENSHOTS||'artifacts/jury-preview');await mkdir(dir,{recursive:true});
 const names=['Анна Миронова','Студия Север','Команда проекта','Илья Лисов'];
 state.accounts[0].email='alex@example.test';
 state.aliasDetail.chat={...state.aliasDetail.chat,title:names[0],addresses:['anna@example.test'],participants:['anna@example.test']};
 state.aliasDetail.threads=[{id:'thread-a',subject:'Встреча в четверг'},{id:'thread-b',subject:'Материалы к демонстрации'}];
 const message=(id,direction,thread,body,time)=>({id,direction,thread_id:thread,body,date:`2026-12-03T${time}:00Z`,subject:thread==='thread-a'?'Встреча в четверг':'Материалы к демонстрации',from:{name:direction==='incoming'?names[0]:'Алексей',email:direction==='incoming'?'anna@example.test':'alex@example.test'},to:[{name:'',email:direction==='incoming'?'alex@example.test':'anna@example.test'}],cc:[],attachments:[],message_id:`<${id}@example.test>`,in_inbox:direction==='incoming',unread:false});
 state.aliasDetail.messages=[message('jury-one','incoming','thread-a','Доброе утро! В четверг предлагаю встретиться в 11:00.\nОбсудим проект и наметим следующие шаги.','09:10'),message('jury-two','outgoing','thread-a','Анна, здравствуйте! Время подходит.\nПодготовлю вопросы к встрече.','09:16'),message('jury-three','incoming','thread-b','Отправляю отдельной темой материалы к демонстрации.\nГлавное — показать, как письма складываются в понятную переписку.','09:24')];
 await context.route(/\/mail\/accounts\/[^/]+\/chats(?:\?.*)?$/,route=>route.fulfill({contentType:'application/json',body:JSON.stringify({chats:names.map((title,i)=>({...state.aliasDetail.chat,id:i?'jury-contact-'+i:'personal-test',legacy_chat_ids:[i?'jury-contact-'+i:'personal-test'],title,last_message:i?'Обсудим детали в переписке':'Материалы к демонстрации',last_activity:'2026-12-03T09:24:00Z'}))})}));
 await page.emulateMedia({reducedMotion:'reduce'});await page.reload();await page.getByRole('button',{name:names[0],exact:false}).click();
 await page.getByRole('button',{name:'Вся доступная история',exact:true}).click();
 const editor=page.getByRole('textbox',{name:'Черновик сообщения'});await editor.fill('Анна, спасибо! Посмотрю материалы до встречи.');await saved(page);
 for(const [theme,width,file] of [['light',1440,'light.png'],['dark',1440,'dark.png'],['light',390,'mobile.png']]){
  await page.setViewportSize({width,height:900});
  if(await page.locator('html').getAttribute('data-theme')!==theme){if(width<700){await page.setViewportSize({width:1440,height:900});}await page.getByRole('button',{name:theme==='dark'?'Включить тёмную тему':'Включить светлую тему'}).click();await page.setViewportSize({width,height:900});}
  await page.evaluate(()=>document.fonts.ready);await page.mouse.move(width-2,2);
  assert.equal(await page.locator('.chat-row.selected').count(),1);assert.equal(await page.locator('.message').count(),3);assert.equal(await page.locator('.history-toolbar').getByText('Частичная история',{exact:true}).count(),0);
  await page.screenshot({path:resolve(dir,file),fullPage:true,animations:'disabled'});
 }
 const newsletter=JSON.parse(await readFile(new URL('./fixtures/jury-newsletter.safe.json',import.meta.url),'utf8'));
 const template=JSON.parse(await readFile(new URL('./fixtures/html-measurement.json',import.meta.url),'utf8'));
 const url=`/mail/accounts/${state.accounts[0].id}/messages/jury-html/html`;
 await context.route('http://localhost:9876'+url+'*',route=>{const id=new URL(route.request().url()).searchParams.get('measure');return route.fulfill({contentType:'text/html',headers:{'Content-Security-Policy':template.policy},body:template.document.replace(template.measurement,id).replace('<p>MEASURED_CONTENT</p>',newsletter.html)});});
 state.aliasDetail.chat={...state.aliasDetail.chat,id:'jury-contact-1',legacy_chat_ids:['jury-contact-1'],title:'Студия Север',addresses:['studio@example.test'],participants:['studio@example.test']};state.aliasDetail.requested_chat_id='jury-contact-1';state.aliasDetail.threads=[{id:'thread-html',subject:'Декабрь: небольшие открытия'}];state.aliasDetail.active_thread_id='thread-html';state.drafts.clear();state.aliasDetail.messages=[{...message('jury-html','incoming','thread-b',newsletter.body,'09:30'),from:{name:'Студия Север',email:'studio@example.test'},subject:'Декабрь: небольшие открытия',thread_id:'thread-html',html_body:newsletter.html,html_document:url,image_status:newsletter.image_status}];
 await page.setViewportSize({width:1440,height:900});await page.reload();await page.getByRole('button',{name:'Студия Север',exact:false}).click();
 assert.equal(await page.locator('.chat-row.selected').count(),1);
 await page.locator('.mail-html-viewer[data-sizing=measured]').waitFor();
 await page.waitForFunction(()=>document.querySelector('[aria-label="Черновик сообщения"]')?.readOnly===false);
 assert.equal(await editor.inputValue(),'');
 await page.frameLocator('iframe.mail-html').locator('img').evaluate(img=>img.decode());
 await page.locator('.message-history').evaluate(el=>{el.scrollTop=0;});await page.mouse.move(1438,2);
 await page.screenshot({path:resolve(dir,'html.png'),fullPage:true,animations:'disabled'});
}));
