import {profileAction,recovery} from './navigation.cjs';
// Chromium WebProfile + native Web Locks; synthetic HTTP, no IdP/credentials/mail access.
import {test,after} from 'node:test';
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {resolve} from 'node:path';
import {chromium} from 'playwright';
const browser=await chromium.launch({headless:true,...(process.env.KUVERT_BROWSER_CHANNEL?{channel:process.env.KUVERT_BROWSER_CHANNEL}:{})}); // Fail, never skip, without Chromium.
after(()=>browser.close());
const origin='http://localhost:9876';
const until=(page,predicate)=>page.waitForFunction(predicate,undefined,{polling:25});
async function setup({hold=false,loseAck=false,noLocks=false}={}){
 const context=await browser.newContext();
 if(noLocks)await context.addInitScript(()=>Object.defineProperty(navigator,'locks',{value:undefined}));
 const state={user:'user-a',family:'family-a',authorized:true,generation:0,calls:[],active:0,maxActive:0,release:null};
 let firstStarted,bothStarted;
 const started=new Promise(resolve=>firstStarted=resolve),twoTabs=new Promise(resolve=>bothStarted=resolve),actors=new Set();
 const held=new Promise(resolve=>state.release=resolve),mutations=new Set();
 const session=()=>({profile:{id:state.user,status:'active',created:1},session:{id:state.family,assurance:'mfa',expires:Date.now()/1000+1800,renewal:true,credential_expires:Date.now()/1000+300,generation:state.generation},csrf_token:'synthetic-csrf'});
 const json=(route,value,status=200)=>route.fulfill({status,contentType:'application/json',body:JSON.stringify(value)});
 await context.route(origin+'/**',async route=>{
  const path=new URL(route.request().url()).pathname;
  if(path==='/auth/options')return json(route,{remember_me:true});
  if(path==='/auth/sessions')return json(route,{sessions:[]});
  if(path==='/auth/session')return json(route,state.authorized?session():{code:'session_expired'},state.authorized?200:401);
  if(path==='/auth/admission')return json(route,{code:'session_expired'},401);
  if(path==='/auth/logout'||path==='/auth/sessions/revoke-all'){state.authorized=false;return json(route,{logged_out:true,revoked:true,provider_revocation_confirmed:true});}
  if(path==='/auth/renew'){
   const body=route.request().postDataJSON();state.calls.push(body);actors.add(route.request().frame().page());if(actors.size===2)bothStarted();state.active++;state.maxActive=Math.max(state.maxActive,state.active);
   try{if(!mutations.has(body.mutation_id)){mutations.add(body.mutation_id);state.generation++;}
    firstStarted();
    if(hold&&state.calls.length===1)await held;
    if(loseAck&&state.calls.length===1)return route.abort('failed');
    return await json(route,{renewed:true,session_id:'family-a'});
   }finally{state.active--;}
  }
  if(path==='/mail/capabilities')return json(route,{synthetic_accounts:true,read_only:false});
  if(path==='/mail/accounts')return json(route,{accounts:[]});
  if(path.startsWith('/mail/'))return json(route,{code:'resource_not_found'},404);
  const file=path==='/'?'web.html':path.slice(1);
  return route.fulfill({contentType:file.endsWith('.js')?'text/javascript':file.endsWith('.css')?'text/css':'text/html',body:await readFile(resolve('dist',file))});
 });
 async function page(){const p=await context.newPage();await p.goto(origin);await p.getByTestId('profile-id').waitFor();assert.equal(await p.evaluate(()=>typeof navigator.locks?.request),noLocks?'undefined':'function');return p;}
 return {context,state,page,started,twoTabs};
}

test('async renewal holds Web Lock until completion; two real tabs serialize',{timeout:15000},async()=>{
 const {context,state,page,started,twoTabs}=await setup({hold:true});
 try{const a=await page(),b=await page();await started;
  await until(a,async()=>{const locks=await navigator.locks.query();return locks.held.some(x=>x.name==='email-messenger-session-renewal')&&locks.pending.some(x=>x.name==='email-messenger-session-renewal');});
  assert.equal(state.calls.length,1);assert.equal(state.maxActive,1);state.release();await twoTabs;
  await until(b,async()=>{const locks=await navigator.locks.query();return locks.held.length===0&&locks.pending.length===0;});
  assert.equal(state.calls.length,2);assert.equal(state.maxActive,1);
  assert.equal(await a.getByTestId('profile-id').textContent(),'user-a');assert.equal(await b.getByTestId('profile-id').textContent(),'user-a');
 }finally{state.release();await context.close();}
});

test('lost renewal ACK retries identical mutation without another generation',{timeout:15000},async()=>{
 const {context,state,page,started}=await setup({hold:true,loseAck:true});
 try{const p=await page();await started;
  // Wait for the real request barrier, then confirm native lock completion in the DOM process.
  const response=p.waitForResponse(r=>r.url().endsWith('/auth/renew'));state.release();await response;
  await until(p,async()=>(await navigator.locks.query()).held.length===0);
  assert.equal(state.calls.length,2);assert.equal(state.calls[0].mutation_id,state.calls[1].mutation_id);assert.equal(state.generation,1);
  assert.equal(await p.getByTestId('profile-id').textContent(),'user-a');
 }finally{await context.close();}
});

for(const action of ['Выйти','Отозвать все мои сессии'])test(`${action} and Bob login ignore delayed Alice renewal`,{timeout:15000},async()=>{
 const {context,state,page,started}=await setup({hold:true});
 try{const p=await page();await started;await until(p,async()=>(await navigator.locks.query()).held.length===1);
  await profileAction(p,action);await p.getByRole('link',{name:'Войти через Keycloak'}).waitFor();assert.equal(await p.getByTestId('profile-id').count(),0);
  state.user='user-b';state.family='family-b';state.authorized=true;
  await profileAction(p,'Обновить профиль');await p.getByTestId('profile-id').waitFor();assert.equal(await p.getByTestId('profile-id').textContent(),'user-b');
  state.release();await until(p,async()=>(await navigator.locks.query()).held.length===0);
  assert.equal(await p.getByTestId('profile-id').textContent(),'user-b');assert.equal(state.generation,1);
 }finally{state.release();await context.close();}
});


test('renewal without Web Locks awaits the same async operation',{timeout:15000},async()=>{
 const {context,state,page,started}=await setup({hold:true,noLocks:true});
 try{const p=await page();await started;assert.equal(state.calls.length,1);assert.equal(state.active,1);
  const completed=p.waitForResponse(r=>r.url().endsWith('/auth/renew')),confirmed=p.waitForResponse(r=>r.url().endsWith('/auth/session'));state.release();await Promise.all([completed,confirmed]);
  assert.equal(state.calls.length,1);assert.equal(await p.getByTestId('profile-id').textContent(),'user-a');
 }finally{state.release();await context.close();}
});
