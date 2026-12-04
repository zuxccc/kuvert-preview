import {useEffect,useState} from 'react';
import type {WebMailTransport} from './web-api';
import {ApiError} from './api';
import {errorText} from './messages';
interface Policy {available:boolean;revision:number;enabled:boolean}
export default function PersonalMailSettings({transport,onChanged}:{transport:WebMailTransport;onChanged:()=>void}) {
 const [policy,setPolicy]=useState<Policy|null>(null),[consent,setConsent]=useState(false),[busy,setBusy]=useState(false),[error,setError]=useState('');
 useEffect(()=>{const abort=new AbortController();void transport.request<Policy>('/personal-policy',{signal:abort.signal}).then(p=>{if(!abort.signal.aborted)setPolicy(p);}).catch(e=>{if(!abort.signal.aborted)setError(errorText(e));});return()=>abort.abort();},[transport]);
 async function refresh(){setBusy(true);try{setPolicy(await transport.request<Policy>('/personal-policy'));setError('');onChanged();}catch(e){setError(errorText(e));}finally{setBusy(false);}}
 async function change(enabled:boolean){if(!policy)return;setBusy(true);setError('');try{
  const next=await transport.request<Policy>('/personal-policy',{method:'PUT',body:JSON.stringify({enabled,expected_revision:policy.revision})});setPolicy(next);setConsent(false);onChanged();
 }catch(e){setError(errorText(e));if(e instanceof ApiError&&e.status===409){try{setPolicy(await transport.request<Policy>('/personal-policy'));onChanged();}catch{/* Keep the explicit error; never resubmit consent automatically. */}}}finally{setBusy(false);}}
 if(policy&&!policy.available&&!policy.enabled)return null;
 return <section className="personal-mail-settings" aria-label="Личный почтовый режим"><h3>Личный почтовый режим</h3>
 <p>Сервер подключается только к вашим ящикам Яндекса и Mail.ru. Он технически получает доступ к паролю приложения и почте во время работы. Разрешения каждого ящика выбираются отдельно.</p>
 <p role="status">{policy?(policy.enabled?'Обычный личный режим включён':'Серверные подключения не разрешены в личном режиме'):'Проверяем режим почты…'}</p>
 {policy&&!policy.enabled&&<><label><input type="checkbox" aria-label="Согласие на личный почтовый режим" checked={consent} disabled={busy} onChange={e=>setConsent(e.target.checked)}/>Разрешаю серверные подключения для моих ящиков и отправку новым адресатам в пределах отдельных разрешений аккаунта.</label><button className="primary-button" disabled={busy||!consent} onClick={()=>void change(true)}>Включить личный режим</button></>}
 {policy?.enabled&&<button className="destructive" disabled={busy} onClick={()=>void change(false)}>Выключить серверные подключения</button>}
 <small>Без списка отдельных адресатов. Один получатель, MIME до 15 МиБ (restricted QA: 1 МиБ), интервал 5 секунд и до 20 попыток в час на ящик. Выключение не отменяет уже начатую отправку и не удаляет сохранённые письма/черновики.</small>
 <button disabled={busy} onClick={()=>void refresh()}>Обновить состояние режима</button>{error&&<p role="alert">{error}</p>}</section>;
}
