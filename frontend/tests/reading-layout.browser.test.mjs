// K3.1.3: synthetic UI only, engine selected by KUVERT_BROWSER_ENGINE.
import {test} from 'node:test';
import assert from 'node:assert/strict';
import {setup,saved,browser} from './m1.browser.test.mjs';
import {mkdir} from 'node:fs/promises';
import {resolve} from 'node:path';
const options={timeout:30000};
async function scenario(action,settings={existing:true,webReal:true}){const fixture=await setup(settings);try{fixture.page.setDefaultTimeout(5000);await action(fixture);}finally{await fixture.context.close();}}
const editor=page=>page.getByRole('textbox',{name:'Черновик сообщения'});

test('K3.1.3 navigation diagnostics: wide mail and short/zoom-sized windows keep account and rail reachable',options,t=>scenario(async({page,state})=>{
 t.diagnostic(`Browser ${browser.version()}; frame-sizing:content-block-size=${await page.evaluate(()=>CSS.supports('frame-sizing','content-block-size'))}`);
 state.aliasDetail.messages=[{id:'wide',direction:'incoming',subject:'Синтетическое письмо',body:'Обычный текст',html_body:'<table width="1800"><tr><td>Широкое синтетическое письмо</td><td>Вторая колонка</td></tr></table>',date:'2026-12-04T09:00:00Z',from:{name:'Тест',email:'sender@example.test'},to:[],cc:[],attachments:[],thread_id:'thread-a'}];
 await page.reload();await page.getByRole('button',{name:/Обычный контакт/}).click();
 for(const [width,height] of [[1440,900],[1024,600],[900,500],[853,500],[701,450],[900,300]]){
  await page.setViewportSize({width,height});
  await page.locator('.sync-panel summary').click();
  const select=page.getByRole('combobox',{name:'Почтовый аккаунт',exact:true});
  const bounds=await select.boundingBox();assert(bounds&&bounds.x>=0&&bounds.y>=0&&bounds.x+bounds.width<=width&&bounds.y+bounds.height<=height);
  assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1),true);
  for(const selector of ['.brand','.list-heading','.sync-panel summary','.product-rail']){
   const box=await page.locator(selector).boundingBox();assert(box&&box.y>=0&&box.y+box.height<=height,`${selector} clipped at ${width}x${height}: ${JSON.stringify(box)}`);
  }
  await page.locator('.sync-panel summary').click();
 }
}));

test('K3.1.3 composer uses a compact context row and 52px pill without reserving an empty save row',options,()=>scenario(async({page})=>{
 for(const width of [1440,820,375]){
  await page.setViewportSize({width,height:800});
  await editor(page).fill('');
  await page.waitForFunction(()=>['','Новый черновик','Сохранено'].includes(document.querySelector('[aria-label="Состояние черновика"]')?.textContent));
  await page.waitForFunction(()=>document.querySelector('[aria-label="Черновик сообщения"]').getBoundingClientRect().height<=35);
  const pill=await page.locator('.compose-module .composer').boundingBox();
  const area=await page.locator('.composer-area').boundingBox();
  assert(pill.height>=48&&pill.height<=52,`pill ${width}: ${pill.height}`);
  assert(area.height<=(width<=700?116:100),`composer ${width}: ${area.height} ${JSON.stringify(await page.locator(".durable-composer").evaluate(el=>Array.from(el.querySelectorAll(":scope>*,.composer-meta>*")).map(x=>({class:x.className,height:x.getBoundingClientRect().height,display:getComputedStyle(x).display}))))}`);
  assert.equal(await page.locator('.composer-meta .active-topic select').getAttribute('aria-label'),'Тема переписки');
  await editor(page).fill('Первая строка\nВторая строка\nТретья строка\nЧетвёртая строка');await saved(page);
  assert((await page.locator('.compose-module .composer').boundingBox()).height>pill.height);
  assert.equal(await page.getByRole('combobox',{name:'Тема переписки'}).inputValue(),'thread-a');
  assert.equal(await page.evaluate(()=>document.documentElement.scrollHeight<=innerHeight+1),true);
 }
}));

test('K3.1.3 CID decodes in the opaque frame without network; unavailable and remote images stay explicit, no external traffic',options,()=>scenario(async({page,state,context})=>{
 const png='data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGNwaPj/HwAFggK/465+UQAAAABJRU5ErkJggg==';
 state.aliasDetail.messages=[{id:'cid-only',direction:'incoming',subject:'Изображения',body:'Текст без изображений',html_body:`<p>Встроенный ресурс</p><img src="${png}" alt="Синтетический CID" width="40"><span class="blocked-image" title="Внешнее изображение заблокировано">▧</span>`,remote_images:{r0:{url:'https://images.example.test/banner'}},image_status:{embedded:1,remote:1,cid_missing:1,unsupported_type:1},date:'2026-12-04T09:00:00Z',from:{name:'Тест',email:'sender@example.test'},to:[],cc:[],attachments:[],thread_id:'thread-a'}];
 let external=0;await context.route('https://**',route=>{external++;return route.abort();});
 await page.reload();await page.getByRole('button',{name:/Обычный контакт/}).click();
 const frame=page.frameLocator('iframe.mail-html');
 await frame.locator('img').evaluate(img=>img.decode());
 assert.equal(await frame.locator('img').evaluate(img=>img.complete&&img.naturalWidth===1),true);
 assert.equal(await page.locator('iframe.mail-html').evaluate(el=>el.contentDocument),null);
 await page.getByText('Внешние изображения заблокированы: relay не настроен',{exact:true}).waitFor();
 await page.locator('.mail-image-controls summary').click();
 assert.equal(await page.getByRole('button',{name:'Загрузить изображения',exact:true}).isDisabled(),true);
 await page.getByText('Нет CID-ресурса в проекции: 1',{exact:true}).waitFor();
 await page.getByText('Неподдерживаемый тип: 1',{exact:true}).waitFor();
 await page.getByRole('button',{name:'Обычный текст',exact:true}).click();
 assert.equal(await page.locator('.message-body').textContent(),'Текст без изображений');
 await page.getByRole('button',{name:'Показать HTML',exact:true}).click();
 await frame.locator('img').evaluate(img=>img.decode());assert.equal(external,0);
 await page.locator('.mail-image-controls summary').click();
 const directory=resolve(process.env.KUVERT_SCREENSHOTS||'artifacts/kuvert-k313');await mkdir(directory,{recursive:true});
 for(const [theme,width] of [['light',1440],['dark',1440],['dark',375]]){
  await page.setViewportSize({width,height:800});
  if(await page.locator('html').getAttribute('data-theme')!==theme)await page.getByRole('button',{name:theme==='dark'?'Включить тёмную тему':'Включить светлую тему'}).click();
  await frame.locator('img').evaluate(img=>img.decode());
  await page.screenshot({path:resolve(directory,`reading-${theme}-${width}.png`),fullPage:true,animations:'disabled'});
 }
}));
