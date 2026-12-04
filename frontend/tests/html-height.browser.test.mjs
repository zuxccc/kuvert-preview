// Actual isolated engines and production-generated document/CSP; synthetic mail only.
import {test} from 'node:test';
import assert from 'node:assert/strict';
import {readFile,mkdir} from 'node:fs/promises';
import {readFileSync} from 'node:fs';
import {createHash} from 'node:crypto';
import {resolve} from 'node:path';
import {setup,saved} from './m1.browser.test.mjs';
const fixture=JSON.parse(readFileSync(new URL('./fixtures/html-measurement.json',import.meta.url),'utf8'));
const style=fixture.document.split('<style>')[1].split('</style>')[0];
const parentPolicy=`default-src 'self';script-src 'self';style-src 'self' 'sha256-${createHash('sha256').update(style).digest('base64')}';frame-src 'self';img-src 'self' data:;connect-src 'self';frame-ancestors 'none';base-uri 'none';form-action 'self'`;
const options={timeout:30000};
const ordinary='<div style="height:900px;background-color:#f0f7fa;padding:16px"><h2>Синтетическое письмо Куверта</h2><p>Полная высота без вложенной вертикальной прокрутки.</p><table width="1100"><tr><td>Первая колонка</td><td>Вторая колонка</td></tr></table></div>';
async function scenario(action,{content=ordinary,srcdoc=false,blocked=false}={}){
 const f=await setup({existing:true,webReal:true});
 try{
  const {page,context,state}=f;page.setDefaultTimeout(5000);
  let requests=0,external=0;
  // Browser mock uses HTTP for its UI transport; Desktop script/style policy remains exact.
  await context.route('http://localhost:9876/',async route=>route.fulfill({contentType:'text/html',headers:{'Content-Security-Policy':srcdoc?fixture.desktop_policy.replace('connect-src ipc: http://ipc.localhost',"connect-src 'self'"):parentPolicy},body:await readFile(resolve('dist/web.html'))}));
  await context.route('https://**',route=>{external++;return route.abort();});
  const url=`/mail/accounts/${state.accounts[0].id}/messages/height-mail/html`;
  await context.route('http://localhost:9876'+url+'*',route=>{
   requests++;
   const query=new URL(route.request().url()).searchParams;
   const id=query.get('measure');assert.match(id,/^[a-f0-9-]{36}$/);
   const doc=fixture.document.replace(fixture.measurement,id).replace('<p>MEASURED_CONTENT</p>',content).replace('data-theme="light"',`data-theme="${query.get('theme')==='dark'?'dark':'light'}"`);
   return route.fulfill({contentType:'text/html',headers:{'Content-Security-Policy':blocked?fixture.policy.replace(/script-src '[^']+'/ ,"script-src 'none'"):fixture.policy},body:doc});
  });
  state.aliasDetail.messages=[{id:'height-mail',message_id:'<height-mail@example.test>',direction:'incoming',subject:'Безопасная полная высота',body:'Полная plain-text альтернатива',html_body:content,...(srcdoc?{}:{html_document:url}),date:'2026-12-04T09:00:00Z',from:{name:'Тестовая рассылка',email:'sender@example.test'},to:[],cc:[],attachments:[],thread_id:'thread-a'}];
  await page.setViewportSize({width:1440,height:900});await page.reload();await page.getByRole('button',{name:/Обычный контакт/}).click();
  await action({...f,frame:page.frameLocator('iframe.mail-html'),stats:()=>({requests,external})});
 }finally{await f.context.close();}
}

test('K3.1.3 measured full height, local horizontal overflow, collapse and theme/mobile sizing keep one history scroll',options,()=>scenario(async({page,frame,stats})=>{
 await page.locator('.mail-html-viewer[data-sizing=measured]').waitFor();
 assert.equal(await page.locator('iframe.mail-html').getAttribute('sandbox'),'allow-scripts');
 assert.equal(await page.locator('iframe.mail-html').evaluate(el=>el.contentDocument),null);
 for(const width of [1440,820,375]){
  await page.setViewportSize({width,height:900});
  await frame.locator('table').waitFor();
  await page.waitForFunction(()=>document.querySelector('iframe.mail-html').getBoundingClientRect().height>900);
  assert.equal(await frame.locator('html').evaluate(el=>el.scrollHeight<=el.clientHeight+1),true,'no nested vertical overflow');
  assert.equal(await frame.locator('html').evaluate(el=>el.scrollWidth>el.clientWidth),true,'wide table only scrolls inside frame');
  assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1&&document.documentElement.scrollHeight<=innerHeight+1),true);
 }
 const expand=page.getByRole('button',{name:'Свернуть',exact:true});await expand.click();
 assert.equal(await page.getByRole('button',{name:'Развернуть',exact:true}).getAttribute('aria-expanded'),'false');
 assert.equal(await page.locator('iframe.mail-html').evaluate(el=>el.style.height),'180px');
 assert(Math.abs((await page.locator('iframe.mail-html').boundingBox()).height-180)<1);
 await page.getByRole('button',{name:'Развернуть',exact:true}).click();
 assert((await page.locator('iframe.mail-html').boundingBox()).height>900);
 assert.equal(stats().external,0);
}));

test('K3.1.3 forged/stale/oversized size messages cannot resize another document',options,()=>scenario(async({page,frame})=>{
 await page.locator('.mail-html-viewer[data-sizing=measured]').waitFor();
 const size=(await page.locator('iframe.mail-html').boundingBox()).height;
 const id=new URL(await page.locator('iframe.mail-html').getAttribute('src'),'http://localhost:9876').searchParams.get('measure');
 await page.evaluate(id=>{
  const child=document.querySelector('iframe.mail-html').contentWindow;
  for(const [source,origin] of [[window,'null'],[child,'http://localhost:9876']]){const event=new MessageEvent('message',{origin,data:{id,height:20,width:20}});Object.defineProperty(event,'source',{value:source});window.dispatchEvent(event);}
 },id);
 for(const data of [{id:'00000000-0000-4000-8000-000000000001',height:1,width:1},{id,height:'10',width:1},{id,height:1000001,width:1},{id,height:2,width:2,extra:'forbidden'},null]){
  await frame.locator('body').evaluate((_el,data)=>parent.postMessage(data,'*'),data);
 }
 assert.equal((await page.locator('iframe.mail-html').boundingBox()).height,size);
}));

test('K3.1.3 exact hash runs only our reporter, CSP blocks sender JS, handlers, external JS/resources and parent inline code',options,()=>scenario(async({page,frame,stats})=>{
 await page.locator('.mail-html-viewer[data-sizing=measured]').waitFor();
 await frame.locator('body').evaluate(el=>{
  const script=document.createElement('script');script.textContent='window.senderXss=true';el.append(script);
  const remote=document.createElement('script');remote.src='https://tracker.example.test/script.js';el.append(remote);
  const image=document.createElement('img');image.setAttribute('onerror','window.senderHandler=true');image.src='https://tracker.example.test/pixel';el.append(image);
  const button=document.createElement('button');button.setAttribute('onclick','window.senderEval=eval("42")');el.append(button);button.click();
 });
 assert.equal(await frame.locator('body').evaluate(()=>window.senderXss||window.senderHandler||window.senderEval),undefined);
 await page.evaluate(()=>{const script=document.createElement('script');script.textContent='window.parentInlineXss=true';document.body.append(script);});
 assert.equal(await page.evaluate(()=>window.parentInlineXss),undefined);
 assert.equal(stats().external,0);
}));

for(const srcdoc of [false,true])test(`K3.1.3 denied measurer falls back without hiding letter; srcdoc inherits parent CSP=${srcdoc}`,options,()=>scenario(async({page,frame})=>{
 await page.locator('.mail-html-viewer[data-sizing=fallback]').waitFor();
 await frame.getByRole('heading',{name:'Синтетическое письмо Куверта'}).waitFor();
 assert((await page.locator('iframe.mail-html').boundingBox()).height<=321);
 assert.equal(await page.locator('iframe.mail-html').evaluate(el=>el.contentDocument),null);
 await page.getByText('Автоматическая высота недоступна.',{exact:false}).waitFor();
 await page.getByRole('button',{name:'Свернуть',exact:true}).click();await page.getByRole('button',{name:'Развернуть',exact:true}).click();
 await page.getByRole('button',{name:'Обычный текст',exact:true}).click();
 assert.equal(await page.locator('.message-body').textContent(),'Полная plain-text альтернатива');
},{srcdoc,blocked:!srcdoc}));

test('K3.1.3 pathological height gets bounded scroll fallback; over-complex DOM uses plain fallback without source edits',options,()=>scenario(async({page,frame,state})=>{
 await page.locator('.mail-html-viewer[data-sizing=measured]').waitFor();
 assert.equal(await page.locator('iframe.mail-html').evaluate(el=>el.style.height),'16000px');
 assert(Math.abs((await page.locator('iframe.mail-html').boundingBox()).height-16000)<1);
 await page.getByText('Автовысота ограничена для безопасности.',{exact:false}).waitFor();
 assert.equal(await frame.locator('html').evaluate(el=>el.scrollHeight>el.clientHeight),true);
 const source='<div>x</div>'.repeat(4097);state.aliasDetail.messages[0].html_body=source;
 await page.reload();await page.getByRole('button',{name:/Обычный контакт/}).click();
 await page.getByText('HTML письма слишком сложный для безопасного просмотра.',{exact:false}).waitFor();
 assert.equal(await page.locator('iframe.mail-html').count(),0);assert.equal(state.aliasDetail.messages[0].html_body,source);
 await page.getByRole('button',{name:'Обычный текст',exact:true}).click();assert.equal(await page.locator('.message-body').textContent(),'Полная plain-text альтернатива');
},{content:'<div style="height:2000px">Длинный синтетический фрагмент</div>'.repeat(12)}));

test('K3.1.3 ResizeObserver grows after local image/layout change, stays idle on stable content; real light/dark/mobile screenshots',options,()=>scenario(async({page,frame})=>{
 await page.locator('.mail-html-viewer[data-sizing=measured]').waitFor();
 await page.evaluate(()=>{window.sizeReports=0;window.addEventListener('message',e=>{if(e.source===document.querySelector('iframe.mail-html')?.contentWindow&&e.data?.height)window.sizeReports++;});});
 await frame.locator('div#kuvert-mail-content>div').evaluate(el=>{el.style.height='1200px';});
 await page.waitForFunction(()=>document.querySelector('iframe.mail-html').getBoundingClientRect().height>1200);
 await frame.locator('#kuvert-mail-content').evaluate(async el=>{const img=document.createElement('img');img.width=80;img.src='data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGNwaPj/HwAFggK/465+UQAAAABJRU5ErkJggg==';el.append(img);await img.decode();});
 await page.waitForFunction(()=>document.querySelector('iframe.mail-html').getBoundingClientRect().height>1300);
 await page.waitForTimeout(200);assert((await page.evaluate(()=>window.sizeReports))<10);
 const dir=resolve(process.env.KUVERT_SCREENSHOTS||'artifacts/kuvert-k313-height');await mkdir(dir,{recursive:true});
 for(const [theme,width] of [['light',1440],['dark',1440],['dark',375]]){
  await page.setViewportSize({width,height:900});
  if(await page.locator('html').getAttribute('data-theme')!==theme)await page.getByRole('button',{name:theme==='dark'?'Включить тёмную тему':'Включить светлую тему'}).click();
  await page.locator('.mail-html-viewer[data-sizing=measured]').waitFor();
  await page.locator('.message-history').evaluate(el=>{el.scrollTop=0;});
  await page.screenshot({path:resolve(dir,`full-height-${theme}-${width}.png`),fullPage:true,animations:'disabled'});
 }
}));


test('K3.1.3 collapse and theme reload preserve Reply, composer text and reject the previous measurement id',options,()=>scenario(async({page,frame})=>{
 await page.locator('.mail-html-viewer[data-sizing=measured]').waitFor();
 const editor=page.getByRole('textbox',{name:'Черновик сообщения'});
 await editor.fill('Сохранить текст при ответе');await saved(page);
 await page.getByRole('button',{name:'Свернуть',exact:true}).click();
 await page.getByRole('button',{name:'Ответить',exact:true}).click();
 assert.equal(await editor.inputValue(),'Сохранить текст при ответе');
 await page.getByText('Ответ на выбранное письмо',{exact:true}).waitFor();
 const oldId=new URL(await page.locator('iframe.mail-html').getAttribute('src'),'http://localhost:9876').searchParams.get('measure');
 await page.getByRole('button',{name:'Включить тёмную тему'}).click();
 await page.locator('.mail-html-viewer[data-sizing=measured]').waitFor();
 assert.equal(await page.getByRole('button',{name:'Развернуть',exact:true}).getAttribute('aria-expanded'),'false');
 await frame.locator('body').evaluate((_el,id)=>parent.postMessage({id,height:40,width:40},'*'),oldId);
 await page.getByRole('button',{name:'Развернуть',exact:true}).click();
 assert((await page.locator('iframe.mail-html').boundingBox()).height>900);
 assert.equal(await editor.inputValue(),'Сохранить текст при ответе');
}));
