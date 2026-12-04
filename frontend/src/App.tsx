import Notification from './Notification';
import MailHtmlViewer from './MailHtmlViewer';
import Brand, {BrandMark} from './Brand';
import {AppearanceSettings,ThemeButton,useTheme} from './appearance';
import DeviceSettings from './DeviceSettings';
import type {DesktopMailContext} from './desktop';
import PersonalMailSettings from './PersonalMailSettings';
import {Dialog,Menu,openSettings} from './ui';
import type {IdentityActions} from './ui';
import RecoverySettings from './RecoverySettings';
import SecuritySettings from './SecuritySettings';
import {recoveryChoice,webRecovery} from './web-recovery';
import type {RecoveryChoice} from './web-recovery';
import DeveloperPanel from './DeveloperPanel';
import {recordTiming} from './performance';
import { useEffect, useMemo, useRef, useState } from 'react';
import type { FormEvent, ReactNode } from 'react';
import { accountPath, ApiError, connectionPayload, chatPath, consumeToken, request as localRequest } from './api';
import { historyPollingNeeded, mergeHistoryMessage } from './sending';
import type { WebMailTransport, WebMailCapabilities } from './web-api';
import { webCapabilities,syncMessages } from './web-api';
import WebAccountAccess from './WebAccountAccess';
import type { Permission } from './WebAccountAccess';
import DurableComposer from './DurableComposer';
import OfflineRecovery from './OfflineRecovery';
import { localRecovery,createRecoveryStore } from './recovery';
import { readSection, writeSection } from './preferences';
import type { ComposerIO } from './compose-io';
import type { DraftContent, DraftSummary } from './drafts';
import { errorText } from './messages';
import { displayTime, fileSize, initials, messageBodyText } from './helpers';
import type { Account, Chat, ChatDetail, Message, Section, SendResponse, Session } from './types';

type IconName = 'mail' | 'chat' | 'refresh' | 'plus' | 'arrow' | 'lock' | 'chevron' | 'close' | 'file' | 'send' | 'reply' | 'back' | 'settings';
function Icon({ name, size = 20 }: { name: IconName; size?: number }) {
  const paths: Record<IconName, ReactNode> = {
    mail: <><rect x="3" y="5" width="18" height="14" rx="3" /><path d="m3 7 9 6 9-6" /></>,
    chat: <path d="M21 11.5a8.5 8.5 0 0 1-8.5 8.5H5l-3 2v-9.5A8.5 8.5 0 0 1 10.5 4h2a8.5 8.5 0 0 1 8.5 7.5Z" />,
    refresh: <><path d="M20 7v5h-5M4 17v-5h5" /><path d="M6.2 6.3a8 8 0 0 1 12.9 2M17.8 17.7a8 8 0 0 1-12.9-2" /></>,
    plus: <path d="M12 5v14M5 12h14" />,
    arrow: <path d="m8 5 7 7-7 7" />,
    lock: <><rect x="5" y="10" width="14" height="11" rx="2" /><path d="M8 10V7a4 4 0 0 1 8 0v3M12 14v3" /></>,
    chevron: <path d="m6 9 6 6 6-6" />,
    close: <path d="m6 6 12 12M18 6 6 18" />,
    file: <><path d="M14 2H6v20h12V6Z" /><path d="M14 2v5h5M9 12h6M9 16h6" /></>,
    send: <><path d="m3 3 18 9-18 9 4-9Z" /><path d="M7 12h14" /></>,
    reply: <><path d="m9 5-6 6 6 6M3 11h10a7 7 0 0 1 7 7" /></>,
    settings: <><path d="M4 7h16M4 17h16"/><circle cx="9" cy="7" r="3"/><circle cx="15" cy="17" r="3"/></>,
    back: <path d="m14 5-7 7 7 7" />,
  };
  return <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">{paths[name]}</svg>;
}
function Avatar({ title, group = false }: { title: string; group?: boolean }) {
  let hash = 0; for (const letter of title) hash = (hash * 31 + letter.charCodeAt(0)) | 0;
  return <span className={`avatar ${group ? 'group-avatar' : ''}`} data-tone={Math.abs(hash)%3}>{group ? <Icon name="chat" size={23} /> : initials(title)}</span>;
}
function ErrorNotice({children,onClose}:{children:ReactNode;onClose?:()=>void}) { return <Notification tone="error" onDismiss={onClose} dismissLabel="Закрыть сообщение об ошибке">{children}</Notification>; }
function MessageBubble({ envelope = false, message, onReply, replyDisabled = false, onCheckSent, onPersistSent, historyActive: _historyActive = false, onDiagnostics,onLoadImages }: { envelope?: boolean; message: Message; onReply: (message: Message) => void; replyDisabled?: boolean; onCheckSent?: (requestId: string) => void; onPersistSent?: (requestId:string)=>void; historyActive?: boolean; onDiagnostics?: (requestId: string) => void;onLoadImages?:()=>Promise<{view:string;loaded:number;unavailable:number}> }) {
  const [info,setInfo]=useState(false);
  const [plain,setPlain]=useState(false),[imageView,setImageView]=useState(''),[imageBusy,setImageBusy]=useState(false),[imageNotice,setImageNotice]=useState('');
  const imageGeneration=useRef(0);
  useEffect(()=>{imageGeneration.current++;setImageView('');setImageNotice('');setImageBusy(false);return()=>{imageGeneration.current++;};},[message.id,message.html_document]);
  async function loadImages(){if(!onLoadImages||imageBusy||!window.confirm('Загрузить изображения этого письма? Уникальные URL могут сообщить отправителю об открытии даже через сервер изображений.'))return;const epoch=imageGeneration.current;setImageBusy(true);try{const result=await onLoadImages();if(imageGeneration.current!==epoch)return;if(!/^[a-f0-9-]{36}$/.test(result.view))throw new Error('Invalid image view');setImageView(result.view);setImageNotice(result.unavailable?'Часть изображений недоступна или заблокирована.':'Изображения загружены для этого просмотра.');}catch(error){if(imageGeneration.current===epoch)setImageNotice(errorText(error));}finally{if(imageGeneration.current===epoch)setImageBusy(false);}}
  const {theme}=useTheme();
  const htmlUrl=message.html_document&&/^\/mail\/accounts\/[A-Za-z0-9_-]{1,128}\/messages\/[A-Za-z0-9_-]{1,128}\/html$/.test(message.html_document)?message.html_document:null;
  return <><article aria-label={`${message.direction==='outgoing'?'Исходящее':'Входящее'} письмо: ${message.subject||'Без темы'}`} data-message-id={message.id} data-thread-id={message.thread_id} className={`message ${message.direction === 'outgoing' ? 'outgoing' : 'incoming'}`}>
    {message.direction === 'outgoing' && <div className="message-sender">Вы</div>}
    {message.direction !== 'outgoing' && <div className="message-sender">{message.from.name || message.from.email || 'Отправитель неизвестен'}</div>}
    {envelope && <div className="message-envelope">{message.from.email} → {message.to.map(item => item.email).join(', ')}</div>}
    <div className="message-subject" title={message.subject}>{message.subject || 'Без темы'}</div>
    {message.html_body&&<div className="mail-reading-controls"><button onClick={()=>setPlain(value=>!value)}>{plain?'Показать HTML':'Обычный текст'}</button><small>{imageView?'Изображения разрешены для этого просмотра':Object.keys(message.remote_images||{}).length&&!onLoadImages?'Внешние изображения заблокированы: relay не настроен':'Внешние ресурсы заблокированы'}</small></div>}
    {message.html_body&&((Object.keys(message.remote_images||{}).length>0)||Object.keys(message.image_status||{}).length>0)&&<details className="mail-image-controls"><summary>Изображения</summary>{Object.keys(message.remote_images||{}).length>0&&<><button disabled={!onLoadImages||!htmlUrl||imageBusy} onClick={()=>void loadImages()}>{imageBusy?'Загружаем…':'Загрузить изображения'}</button>{!onLoadImages&&<small>Сервер безопасной загрузки не настроен. Прямая загрузка раскрывает IP устройства.</small>}</>}<small>Встроенных изображений в проекции: {message.image_status?.embedded||0}. PNG/JPEG: до 256 КиБ на изображение, 1 МиБ на письмо. Обычные вложения не открываются автоматически.</small>{Object.entries(message.image_status||{}).filter(([reason])=>!['remote','embedded'].includes(reason)).map(([reason,count])=><small key={reason}>{({cid_missing:'Нет CID-ресурса в проекции',cid_ambiguous:'Неоднозначный CID',unsupported_type:'Неподдерживаемый тип',invalid_image:'Изображение не прошло проверку',resource_limit:'Превышен лимит ресурсов',unavailable:'Изображение недоступно'} as Record<string,string>)[reason]||'Изображение недоступно'}: {count}</small>)}{imageNotice&&<small role="status">{imageNotice}</small>}</details>}
    {message.html_body&&!plain?<MailHtmlViewer content={message.html_body} documentUrl={htmlUrl} theme={theme} view={imageView} subject={message.subject||''}/>:<div className="message-body">{messageBodyText(message)}</div>}
    {message.attachments.length > 0 && <div className="attachments">{message.attachments.map((attachment, index) => <div className="attachment" key={`${attachment.filename}-${index}`}><Icon name="file" size={24} /><span><strong>{attachment.filename || 'Вложение'}</strong><small>{fileSize(attachment.size)} · {attachment.content_type}</small></span></div>)}<small>Показаны сведения о вложениях. Скачивание пока недоступно.</small></div>}
    <footer className="message-footer"><button className="message-reply" aria-label="Ответить" disabled={replyDisabled || (!!message.send_status && message.send_status !== 'accepted')} onClick={() => onReply(message)} title="Ответить на это письмо"><Icon name="reply" size={15} /><span>Ответить</span></button><time>{displayTime(message.date, true)}</time>{message.send_status && <span className={`message-send-status ${message.send_status}`} title="Принято почтовым сервером; доставка и прочтение не подтверждены">{message.send_status === 'accepted' ? (['failed', 'uncertain'].includes(message.sent_persistence || '') || message.sent_job_state === 'waiting_credentials' ? 'Отправлено · Требуется проверка истории' : 'Отправлено') : message.send_status === 'failed' ? 'Не отправлено' : 'Результат уточняется'}</span>}
      <Menu label="Сведения о письме"><button role="menuitem" disabled={replyDisabled} onClick={()=>onReply(message)}>Ответить</button><button role="menuitem" onClick={()=>setInfo(true)}>Сведения о письме</button>{onPersistSent&&message.send_request_id&&message.send_status==='accepted'&&message.sent_persistence!=='persisted'&&<button role="menuitem" onClick={()=>onPersistSent(message.send_request_id!)}>Сохранить копию в истории</button>}</Menu></footer>{message.send_status === 'accepted' && message.sent_persistence !== 'persisted' && !message.send_reconciled && message.send_request_id && onCheckSent && <button className="message-reply" disabled={replyDisabled} onClick={() => onCheckSent(message.send_request_id!)}>Проверить сохранение истории</button>}
  </article>{info&&<Dialog title="Сведения о письме" onClose={()=>setInfo(false)} closeLabel="Закрыть сведения о письме"><h3>{message.subject||'Без темы'}</h3><dl><dt>От</dt><dd>{message.from.name} &lt;{message.from.email}&gt;</dd><dt>Кому</dt><dd>{message.to.map(item=>item.email).join(', ')}</dd>{message.cc.length>0&&<><dt>Копия</dt><dd>{message.cc.map(item=>item.email).join(', ')}</dd></>}</dl><details><summary>Технические сведения</summary><dl><dt>Message-ID</dt><dd>{message.message_id||'Отсутствует'}</dd><dt>In-Reply-To</dt><dd>{message.in_reply_to||'Отсутствует'}</dd><dt>References</dt><dd>{message.references.join(' ')||'Отсутствуют'}</dd><dt>Цепочка</dt><dd>{message.thread_id}</dd></dl>{message.send_request_id&&onDiagnostics&&<button onClick={()=>onDiagnostics(message.send_request_id!)}>Диагностика отправки</button>}</details></Dialog>}</>;
}
export default function App({web,identity,desktop,profileMenu,onIdentitySettings}: {web?: WebMailTransport;identity?:IdentityActions;desktop?:DesktopMailContext;profileMenu?:ReactNode;onIdentitySettings?:(section:string)=>void} = {}) {
  function request<T>(token: string, path: string, options: RequestInit = {}): Promise<T> { return web ? web.request<T>(path,options) : desktop ? desktop.request<T>(path,options) : localRequest<T>(token,path,options); }
  const [token] = useState(() => web ? '' : consumeToken());
  const [mailCapabilities,setMailCapabilities]=useState<WebMailCapabilities|null>(null);
  const realRead=!!mailCapabilities?.real_read_accounts;
  const synthetic=!!mailCapabilities?.synthetic_accounts;
  const realSending=!!mailCapabilities?.real_sending;
  const [settingsOpen,setSettingsOpen]=useState(false),[developerOpen,setDeveloperOpen]=useState(false);
  const sendMode=synthetic||realSending;
  const [scenarioMode,setScenarioMode]=useState<string|null>(null);
  const [bufferChoice,setBufferChoice]=useState<RecoveryChoice>(()=>web?recoveryChoice(web.userId):null);
  const [settingsSection,setSettingsSection]=useState('accounts');
  useEffect(()=>{const open=(e:Event)=>{setSettingsSection((e as CustomEvent<string>).detail);setSettingsOpen(true);};const choice=()=>{if(web)setBufferChoice(recoveryChoice(web.userId));};window.addEventListener('email-messenger-settings',open);window.addEventListener('storage',choice);window.addEventListener('email-messenger-recovery-preference',choice);return()=>{window.removeEventListener('email-messenger-settings',open);window.removeEventListener('storage',choice);window.removeEventListener('email-messenger-recovery-preference',choice);};},[web]);
  const [accessPanel, setAccessPanel] = useState<'connect'|'permissions'|'settings'|null>(null);
  const permissionGeneration=useRef(0);
  const [permissions, setPermissions] = useState<Permission[]|null>(null);
  const canRead = !web || !!permissions?.find(row => row.purpose === 'interactive_read' && row.enabled);
  const [session, setSession] = useState<Session | null>(null);
  const [accounts, setAccounts] = useState<Account[]>([]);
  const [accountId, setAccountId] = useState(() => {try{return localStorage.getItem(web?`email-messenger-web-active-account:${web.userId}`:desktop&&desktop.scope!=='legacy-local'?`email-messenger-desktop-account:${desktop.scope}`:'email-messenger-account')||'';}catch{return '';}});
  const sectionKey=(id:string)=>web?`${web.userId}:${id}`:desktop&&desktop.scope!=='legacy-local'?`${desktop.scope}:${id}`:id;
  const [sectionChoice, setSectionChoice] = useState<{account:string;value:Section}>(() => ({account:accountId,value:readSection(sectionKey(accountId))}));
  const section = sectionChoice.account === accountId ? sectionChoice.value : readSection(sectionKey(accountId));
  function setSection(value: Section) { writeSection(sectionKey(accountId),value); setSectionChoice({account:accountId,value}); }
  const [chats, setChats] = useState<Chat[]>([]);
  const [chatId, setChatId] = useState('');
  const [detail, setDetail] = useState<ChatDetail | null>(null);
  const [view, setView] = useState<'inbox' | 'all'>('inbox');
  const [revision, setRevision] = useState(0);
  const [busy, setBusy] = useState('');
  const [loading, setLoading] = useState(true);
  const [chatLoading, setChatLoading] = useState(false);
  const listOwner=useRef(''),detailOwner=useRef('');
  const [detailLoading, setDetailLoading] = useState(false);
  const [error, setError] = useState('');
  const [dismissedConnectionAccounts,setDismissedConnectionAccounts]=useState<Set<string>>(()=>new Set());
  function dismissAccountError(){setDismissedConnectionAccounts(previous=>new Set(previous).add(accountId));}
  const syncActive=useRef(false),syncOperations=useRef(new Map<string,string>());
  const [syncPending,setSyncPending]=useState<string|null>(null);
  const [syncProblem,setSyncProblem]=useState<{account:string;message:string}|null>(null);
  const [form, setForm] = useState<'add' | 'unlock' | null>(null);
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [provider, setProvider] = useState('yandex');
  useEffect(()=>{if(!desktop)return;const open=(event:Event)=>{const value=(event as CustomEvent<{email:string;provider:string}>).detail;if(value&&['yandex','mailru'].includes(value.provider)){setEmail(value.email);setProvider(value.provider);setPassword('');setForm('add');}};window.addEventListener('email-messenger-connect-local',open);return()=>window.removeEventListener('email-messenger-connect-local',open);},[desktop]);
  const [remember, setRemember] = useState(false);
  const [replyTarget, setReplyTarget] = useState<Message | null>(null);
  const [composeId, setComposeId] = useState<string | null>(null);
  const [copyContent, setCopyContent] = useState<DraftContent | undefined>();
  const [draftList, setDraftList] = useState<DraftSummary[]>([]);
  const [draftNext, setDraftNext] = useState<number | null>(null);
  const [localDraftIds, setLocalDraftIds] = useState<string[]>([]);
  const [showDrafts, setShowDrafts] = useState(false);
  const [sendDiagnostics, setSendDiagnostics] = useState<object | null>(null);
  const historyEnd = useRef<HTMLDivElement>(null);
  const account = accounts.find(item => item.id === accountId);
  const recovery=useMemo(()=>web&&account?.workspace_id ? webRecovery(web,account.workspace_id) : desktop&&desktop.scope!=='legacy-local'?createRecoveryStore(`email-messenger-desktop-recovery:${desktop.scope}`,`email-messenger-desktop:${desktop.scope}`):localRecovery,[web,account?.workspace_id,desktop]);
  const {recoveries,removeDeletedRecovery,announceDeleted}=recovery;
  const io:ComposerIO|undefined=useMemo(()=>web?{web:true,recovery,localEdits:()=>recoveryChoice(web.userId)==='enabled',request:<T,>(_auth:string,path:string,options?:RequestInit)=>web.request<T>(path,options)}:desktop?{web:false,recovery,legacyNamespace:desktop.scope==='legacy-local'?'':`desktop:${desktop.scope}:`,request:<T,>(_auth:string,path:string,options?:RequestInit)=>desktop.request<T>(path,options)}:undefined,[web,recovery,desktop]);
  const composeAllowed=!web || (sendMode&&!!account?.workspace_id&&canRead);
  const composerSession=useMemo(()=>web?{...webCapabilities,real_mail:realRead&&realSending,real_send_confirmation:realSending&&mailCapabilities?.confirm_real_send!==false,sending_enabled:sendMode&&canRead&&(!realRead||mailCapabilities?.network_authorized===true)&&(!synthetic||scenarioMode!==null)&&!!permissions?.some(p=>p.purpose==='mail_send'&&p.enabled),automatic_sent_accounts:sendMode&&permissions?.some(p=>p.purpose==='sent_persistence'&&p.enabled)?[accountId]:[]}:session?.local_sent_consent?{...session,automatic_sent_accounts:[accountId]}:session,[web,session,permissions,canRead,accountId,scenarioMode,synthetic,sendMode,realSending,realRead,mailCapabilities?.confirm_real_send,mailCapabilities?.network_authorized]);
  const currentContext = useRef({ accountId, chatId });
  currentContext.current = { accountId, chatId };
  const historyRequestIds = JSON.stringify(Array.from(new Set(
    detail?.messages.filter(historyPollingNeeded).map(item => item.send_request_id).filter((id): id is string => !!id) || []
  )).sort());
  useEffect(() => {
    if (!accountId || !composerSession?.automatic_sent_accounts?.includes(accountId) || historyRequestIds === '[]') return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    let failures = 0;
    const ids: string[] = JSON.parse(historyRequestIds);
    async function poll() {
      try {
        // Only local journal reads; no SMTP, APPEND or draft/selection handler.
        for (const id of ids) {
          const result = await request<SendResponse>(token, `${accountPath(accountId)}/sends/${encodeURIComponent(id)}`, { signal: controller.signal });
          if (controller.signal.aborted) return;
          setDetail(current => current && currentContext.current.accountId === accountId
            ? { ...current, messages: current.messages.map(message => mergeHistoryMessage(message, result.send)) } : current);
        }
        failures = 0;
      } catch {
        if (controller.signal.aborted) return;
        failures += 1;
        if (failures >= 3) {
          setError('Не удалось обновить статус истории. Отправка не повторялась; обновите переписку или проверьте сохранение истории.');
          return;
        }
      }
      if (!controller.signal.aborted) timer = setTimeout(() => { void poll(); }, 1500);
    }
    timer = setTimeout(() => { void poll(); }, 500);
    return () => { controller.abort(); clearTimeout(timer); };
  }, [token, accountId, composerSession, historyRequestIds]);
  function refreshMailPolicy(){if(!web)return;void web.request<WebMailCapabilities>('/capabilities').then(setMailCapabilities).catch(problem=>setError(errorText(problem)));const selected=accountId;if(selected)void web.request<{permissions:Permission[]}>(`${accountPath(selected)}/permissions`).then(d=>{if(currentContext.current.accountId===selected)updatePermissions(d.permissions);}).catch(problem=>{if(currentContext.current.accountId===selected)setError(errorText(problem));});}
  async function loadAccounts() {
    const data = await request<{ accounts: Account[] }>(token, '/accounts');
    setAccounts(data.accounts.map(item => web ? {...item,credential_available:item.credential_available??true,coverage:item.coverage??'partial',freshness:item.freshness??'current',limit:item.limit??50,error:item.error??null} : item));
    setAccountId(current => data.accounts.some(item => item.id === current) ? current : data.accounts[0]?.id || '');
  }
  useEffect(() => {
    let ignore = false;
    async function start() {
      try {
        const [capabilities, data, mailCaps] = await Promise.all([web ? Promise.resolve(webCapabilities) : request<Session>(token, '/session'), request<{ accounts: Account[] }>(token, '/accounts'),web?web.request<WebMailCapabilities>('/capabilities'):Promise.resolve(null)]);
        if (ignore) return;
        setMailCapabilities(mailCaps);setSession(capabilities); setAccounts(data.accounts.map(item => web ? {...item,credential_available:item.credential_available??true,coverage:item.coverage??'partial',freshness:item.freshness??'current',limit:item.limit??50,error:item.error??null} : item));
        setAccountId(current => data.accounts.some(item => item.id === current) ? current : data.accounts[0]?.id || '');
      } catch (problem) { if (!ignore) setError(errorText(problem)); }
      finally { if (!ignore) setLoading(false); }
    }
    void start(); return () => { ignore = true; };
  }, [token]);
  useEffect(() => { if(accountId){try{localStorage.setItem(web?`email-messenger-web-active-account:${web.userId}`:desktop&&desktop.scope!=='legacy-local'?`email-messenger-desktop-account:${desktop.scope}`:'email-messenger-account',accountId);}catch{/* optional UI preference */}} setChatId(''); setDetail(null); setComposeId(null); setCopyContent(undefined); setReplyTarget(null); setSendDiagnostics(null); }, [accountId]);
  function selectAccount(id:string) { if(id===currentContext.current.accountId)return; ++permissionGeneration.current; currentContext.current={accountId:id,chatId:''}; setAccountId(id); setChatId(''); setDetail(null); setChats([]); setPermissions(null); setDraftList([]);setLocalDraftIds([]);setDraftNext(null);setShowDrafts(false);setError(''); setAccessPanel(null); }
  function updatePermissions(rows:Permission[]) { ++permissionGeneration.current; setPermissions(rows); if (!rows.some(row=>row.purpose==='interactive_read'&&row.enabled)) {setChats([]);setDetail(null);setChatId('');} }
  useEffect(() => {
    if (!web || !accountId) return;
    const target=accountId,controller=new AbortController(),sequence=++permissionGeneration.current;setPermissions(null);
    void web.request<{permissions:Permission[]}>(`${accountPath(target)}/permissions`,{signal:controller.signal})
      .then(data=>{if(!controller.signal.aborted&&currentContext.current.accountId===target&&sequence===permissionGeneration.current)updatePermissions(data.permissions);})
      .catch(problem=>{if(!controller.signal.aborted&&currentContext.current.accountId===target&&sequence===permissionGeneration.current){setPermissions([]);setError(errorText(problem));}});
    return()=>controller.abort();
  },[web,accountId]);
  useEffect(()=>{if(!web||!synthetic||!accountId||!canRead)return;const controller=new AbortController();setScenarioMode(null);
    void web.request<{mode:string}>(`${accountPath(accountId)}/synthetic-scenario`,{signal:controller.signal}).then(data=>{if(!controller.signal.aborted)setScenarioMode(data.mode);}).catch(problem=>{if(!controller.signal.aborted)setError(errorText(problem));});return()=>controller.abort();
  },[web,accountId,canRead,synthetic]);
  useEffect(() => {
    if (!accountId || !canRead) { setChats([]); return; }
    const owner=`${accountId}/${section}`;if(listOwner.current!==owner)setChats([]);listOwner.current=owner;
    const controller = new AbortController(); setChatLoading(true);
    request<{ chats: Chat[] }>(token, `${accountPath(accountId)}/chats?section=${section}`, { signal: controller.signal })
      .then(data => { if (!controller.signal.aborted && currentContext.current.accountId===accountId) setChats(data.chats); })
      .catch(problem => { if (!controller.signal.aborted && currentContext.current.accountId===accountId) {setError(errorText(problem)); if(web&&problem instanceof ApiError&&problem.status===403)updatePermissions([]);} })
      .finally(() => { if (!controller.signal.aborted) setChatLoading(false); });
    return () => controller.abort();
  }, [token, accountId, section, revision, canRead]);
  useEffect(() => {
    if (!accountId || !chatId || !canRead) { setDetail(null); return; }
    const owner=`${accountId}/${chatId}`;if(detailOwner.current!==owner)setDetail(null);detailOwner.current=owner;
    const controller = new AbortController(); setDetailLoading(true);
    request<ChatDetail>(token, `${chatPath(accountId, chatId)}?view=${view}`, { signal: controller.signal })
      .then(data => { if (!controller.signal.aborted && currentContext.current.accountId===accountId && currentContext.current.chatId===chatId) {setDetail(data);const started=performance.now();requestAnimationFrame(()=>recordTiming('render',performance.now()-started));} })
      .catch(problem => { if (!controller.signal.aborted && currentContext.current.accountId===accountId && currentContext.current.chatId===chatId) {setError(errorText(problem)); if(web&&problem instanceof ApiError&&problem.status===403)updatePermissions([]);} })
      .finally(() => { if (!controller.signal.aborted) setDetailLoading(false); });
    return () => controller.abort();
  }, [token, accountId, chatId, view, revision, canRead]);
  useEffect(() => { historyEnd.current?.scrollIntoView({ behavior: 'instant' }); }, [detail]);

  function openChat(chat: Chat) { if(web&&chat.id===currentContext.current.chatId&&detail)return;if(chat.id!==currentContext.current.chatId||!detail){setDetail(null);setDetailLoading(true);} currentContext.current={accountId,chatId:chat.id}; setComposeId(null); setCopyContent(undefined); setChatId(chat.id); setReplyTarget(null); setView(section === 'inbox' ? 'inbox' : 'all'); }
  function changeSection(next: Section) { if(next===section)return; currentContext.current={accountId,chatId:''};setChats([]);setDetail(null);setSection(next); setChatId(''); setComposeId(null); }
  function newConversation() { setChatId(''); setDetail(null); setComposeId(crypto.randomUUID()); setCopyContent(undefined); }
  function copyDraft(nextAccount: string, content: DraftContent) {
    const nextId = crypto.randomUUID();
    // Buffer the explicit copy before navigation, including on another account.
    const writer = crypto.randomUUID();
    Promise.resolve(recovery).then(async ({ bufferEdit }) => {
      await bufferEdit({ key: `${nextAccount}/${nextId}/${writer}`, account: nextAccount, draft: nextId, writer, sequence: 1, revision: 0,
        content: { ...content, chat_id: null, mode: 'new', compose_thread_id: null, reply_message_id: null }, updated: Date.now() });
      if (nextAccount !== accountId) { setAccountId(nextAccount); }
      else { setChatId(''); setDetail(null); setComposeId(nextId); setCopyContent(undefined); }
      setShowDrafts(true); setRevision(v => v + 1);
    }).catch(() => setError('Не удалось сохранить отдельную копию. Исходный черновик оставлен без изменений.'));
  }
  useEffect(() => {
    if (!accountId || !canRead || (web&&!sendMode)) return;
    let cancelled = false;
    void request<{ drafts: DraftSummary[]; next_offset: number | null }>(token, `${accountPath(accountId)}/drafts`).then(data => { if (!cancelled) { setDraftList(data.drafts); setDraftNext(data.next_offset); } }).catch(() => { if (!cancelled) setDraftList([]); });
    void recoveries(accountId).then(rows => { if (!cancelled) setLocalDraftIds([...new Set(rows.map(r => r.draft))]); }).catch(() => undefined);
    return () => { cancelled = true; };
  }, [accountId, revision, showDrafts,canRead,sendMode]);
  async function deletionRequest<T>(path: string, options: RequestInit = {}): Promise<T> {
    const controller = new AbortController(); const deadline = setTimeout(() => controller.abort(),45000);
    try { return await request<T>(token,path,{...options,signal:controller.signal}); } finally { clearTimeout(deadline); }
  }
  async function deleteAllDrafts() {
    if (!accountId || busy) return;
    const target = accountId;
    const tokenId = crypto.randomUUID();
    setBusy('delete-preview');
    try {
      const preview = await deletionRequest<{items:{draft_id:string;expected_revision:number}[]}>(`${accountPath(target)}/draft-deletion-preview`);
      const records = await recoveries(target);
      const inspection = { account:target, local:[] as {draft_id:string;expected_revision:number}[], dirty:false, protected:[] as string[], buffers:[] as {key:string;sequence:number}[] };
      window.dispatchEvent(new CustomEvent(recovery.events.inspect,{detail:inspection}));
      const protectedIds = new Set([...records.filter(row => row.request).map(row => row.draft),...inspection.protected]);
      const items = new Map(preview.items.filter(item => !protectedIds.has(item.draft_id)).map(item => [item.draft_id,item]));
      for (const row of [...records.filter(row => !row.request && row.revision === 0).map(row => ({draft_id:row.draft,expected_revision:0})), ...inspection.local]) {
        if (!protectedIds.has(row.draft_id) && !items.has(row.draft_id)) {
          // Do not treat a stale recovery record as proof that SQLite is absent.
          try { await request(token, `${accountPath(target)}/drafts/${row.draft_id}`); }
          catch (error) { if (error instanceof ApiError && error.status === 404) items.set(row.draft_id,row); }
        }
      }
      if (currentContext.current.accountId !== target) return;
      const latest = { account:target, local:[], dirty:false, protected:[] as string[], buffers:[] as {key:string;sequence:number}[] };
      window.dispatchEvent(new CustomEvent(recovery.events.inspect,{detail:latest}));
      latest.protected.forEach(id => items.delete(id));
      if (!items.size) { setError('Нет доступных для удаления черновиков. Непроверенные отправки сохранены.'); return; }
      const warning = ' Несинхронизированные изменения этих черновиков в этом браузере также будут удалены.';
      if (!window.confirm(`Удалить доступные черновики текущего аккаунта: ${items.size}?${warning} Непроверенные отправки не удаляются.`)) return;
      const selected = [...items.values()];
      window.dispatchEvent(new CustomEvent(recovery.events.freeze,{detail:{account:target,items:selected,token:tokenId}}));
      setBusy('delete-drafts');
      let result: {deleted:typeof selected};
      try { result = await deletionRequest<{deleted:typeof selected}>(`${accountPath(target)}/draft-deletions`, {method:'POST',body:JSON.stringify({operation_id:tokenId,items:selected})}); }
      catch (error) {
        if (error instanceof ApiError && error.status > 0 && error.status < 500) throw error;
        try { result = await deletionRequest<{deleted:typeof selected}>(`${accountPath(target)}/draft-deletions/${tokenId}`); }
        catch { setError('Не удалось подтвердить удаление. Исходный текст оставлен в редакторе; проверьте список перед повтором.'); return; }
      }
      try { await removeDeletedRecovery(target,result.deleted,[...records,...inspection.buffers,...latest.buffers]); }
      catch { setError('Черновики удалены в приложении, но очистку локальных копий подтвердить не удалось.'); }
      announceDeleted(target,result.deleted,tokenId);
    } catch (problem) { setError(errorText(problem)); }
    finally { window.dispatchEvent(new CustomEvent(recovery.events.unfreeze,{detail:{token:tokenId}})); setBusy(''); }
  }
  useEffect(() => {
    const removed = (data: {account:string;items:{draft_id:string}[]}) => {
      if (currentContext.current.accountId !== data.account) return;
      const ids = new Set(data.items.map(item => item.draft_id));
      setDraftList(rows => rows.filter(row => !ids.has(row.draft_id))); setLocalDraftIds(rows => rows.filter(id => !ids.has(id)));
    };
    const listener = (event:Event) => removed((event as CustomEvent).detail);
    window.addEventListener(recovery.events.deleted,listener);
    const channel = typeof BroadcastChannel !== 'undefined' ? new BroadcastChannel(recovery.channel) : null;
    if (channel) channel.onmessage = event => removed(event.data);
    return () => { window.removeEventListener(recovery.events.deleted,listener); channel?.close(); };
  }, [recovery,web]);
  async function moreDrafts() {
    if (draftNext === null) return;
    const target = accountId;
    try {
      const data = await request<{ drafts: DraftSummary[]; next_offset: number | null }>(token, `${accountPath(target)}/drafts?offset=${draftNext}`);
      if (currentContext.current.accountId !== target) return;
      setDraftList(rows => [...new Map([...rows, ...data.drafts].map(row => [row.draft_id, row])).values()]); setDraftNext(data.next_offset);
    } catch (problem) { setError(errorText(problem)); }
  }
  async function inspectSync(target:string) {
    if(!web)return;
    const result=await web.request<{state:string;code?:string;operation_id?:string}>(`${accountPath(target)}/sync-status`);
    if(currentContext.current.accountId!==target)return;
    if(result.state==='running'){
      if(result.operation_id)syncOperations.current.set(target,result.operation_id);
      setSyncPending(target);setError('Обновление ещё выполняется на сервере. Сохранённая история доступна.');
      return;
    }
    setSyncPending(null);await loadAccounts();
    if(currentContext.current.accountId!==target)return;
    setRevision(value=>value+1);
    const matches=result.operation_id===syncOperations.current.get(target);
    if(result.state==='succeeded'&&matches){setSyncProblem(null);setError('');}
    else if(result.state==='failed'&&matches){const message=syncMessages[result.code||'']||'Обновление прервано. Сохранённая история доступна.';setSyncProblem({account:target,message});setError(message);}
    else setError('Результат этой операции не подтверждён. Сохранённая история обновлена; новое обновление запускается только вручную.');
  }
  async function verifySync(){if(!account||syncActive.current)return;const target=account.id;syncActive.current=true;setBusy('sync');try{await inspectSync(target);}catch(problem){if(currentContext.current.accountId===target)setError(errorText(problem));}finally{syncActive.current=false;setBusy('');}}
  async function sync(limit = account?.limit || 50) {
    if (!account||syncActive.current||syncPending===account.id) return;
    const target=account.id;syncActive.current=true;const operationId=crypto.randomUUID();syncOperations.current.set(target,operationId);
    setBusy('sync'); setError('');
    try { await request<Account>(token, `${accountPath(target)}/sync`, { method: 'POST', body: JSON.stringify({ limit,operation_id:operationId }) }); if(currentContext.current.accountId!==target)return; setSyncPending(null);setSyncProblem(null); await loadAccounts(); if(currentContext.current.accountId===target)setRevision(value => value + 1); }
    catch (problem) {
      if(currentContext.current.accountId!==target)return;
      setDismissedConnectionAccounts(previous=>new Set([...previous].filter(id=>id!==target)));
      setSyncProblem({account:target,message:errorText(problem)});setError(errorText(problem));
      if(web&&problem instanceof ApiError&&(problem.status===0||problem.code==='mail_busy')){
        setSyncPending(target);try{await inspectSync(target);}catch{/* Unknown result: keep explicit status check, never repeat sync. */}
      }else{if(web&&problem instanceof ApiError&&problem.status===403)updatePermissions([]);await loadAccounts().catch(()=>undefined);}
    }finally {syncActive.current=false;setBusy('');}
  }
  async function connect(event: FormEvent) {
    event.preventDefault(); const secret = password; setPassword(''); setBusy('connect'); setError('');
    try {
      const connected = await request<Account>(token, form === 'unlock' && account ? `${accountPath(account.id)}/unlock` : '/accounts', { method: 'POST', body: JSON.stringify(connectionPayload(provider, email, secret, remember, form === 'unlock')) });
      await loadAccounts(); setAccountId(connected.id); setForm(null); setEmail(''); setBusy('sync');
      await request<Account>(token, `${accountPath(connected.id)}/sync`, { method: 'POST', body: JSON.stringify({ limit: connected.limit || 50 }) });
      await loadAccounts(); setRevision(value => value + 1);
    } catch (problem) { setError(errorText(problem)); }
    finally { setBusy(''); }
  }
  async function checkSent(requestId: string,action:'check'|'persist'='check') {
    try {
      await request(token, `${accountPath(accountId)}/sends/${requestId}/sent`, { method: 'POST', body: JSON.stringify({ action }) });
      setRevision(v => v + 1);
    } catch (problem) { setError(errorText(problem)); }
  }
  function showForm(mode: 'add' | 'unlock') { if(web){setAccessPanel('connect');return;} setForm(mode); setPassword(''); setRemember(false); setError(''); }

  return <div className={`app-shell ${chatId || composeId ? 'chat-open' : ''}`}>
    <nav className="product-rail" aria-label="Главная навигация">
      <span className="rail-brand" title="Куверт"><BrandMark size={30}/><span className="sr-only">Куверт</span></span>
      <button className="rail-compose" aria-label="Новая переписка" title="Новая переписка" disabled={!account||!composeAllowed} onClick={newConversation}><Icon name="plus"/></button>
      <div className="rail-sections" role="group" aria-label="Разделы почты"><button aria-label="Входящие" title="Входящие" aria-pressed={section==='inbox'&&!showDrafts} onClick={()=>{setShowDrafts(false);changeSection('inbox');}}><Icon name="mail"/></button>
      <button aria-label="Диалоги" title="Диалоги" aria-pressed={section==='dialogs'&&!showDrafts} onClick={()=>{setShowDrafts(false);changeSection('dialogs');}}><Icon name="chat"/></button>
      <button aria-label="Черновики" title="Черновики" aria-pressed={showDrafts} disabled={!account||!composeAllowed} onClick={()=>setShowDrafts(v=>!v)}><Icon name="file"/></button></div>
      <div className="rail-bottom" role="group" aria-label="Сервисные действия"><ThemeButton/><button aria-label="Настройки" title="Настройки" onClick={()=>setSettingsOpen(true)}><Icon name="settings"/></button>{profileMenu}</div>
    </nav>
    <aside className="sidebar">
      <header className="brand"><Brand/><span className="runtime-label">{web?'Web':desktop?'Desktop':'Локально'}</span></header>
      <div className="account-row"><label className="account-select"><span>ПОЧТОВЫЙ АККАУНТ</span><select aria-label="Почтовый аккаунт" value={accountId} onChange={event => selectAccount(event.target.value)} disabled={(busy !== ''&&busy!=='sync') || !accounts.length}>{!accounts.length && <option value="">Подключите почтовый ящик</option>}{accounts.map(item => <option value={item.id} key={item.id}>{item.email}{web ? ` · ${item.provider==='mailru'?'Mail.ru':'Яндекс'}${realRead?'':' (тест)'}` : ''}</option>)}</select></label><button className="icon-button add-account" title="Подключить аккаунт" aria-label="Подключить аккаунт" onClick={() => showForm('add')} disabled={!!busy || !session}><Icon name="plus" /></button></div>
      {showDrafts && account && <div className="draft-list"><button onClick={() => setRevision(v => v + 1)}>Обновить черновики</button><button disabled={!!busy||!composeAllowed} onClick={() => void deleteAllDrafts()}>Удалить все</button>{draftList.map(row => <button key={row.draft_id} disabled={!composeAllowed} onClick={() => { setCopyContent(undefined); setReplyTarget(null); if (row.context_key.startsWith('chat:')) { setComposeId(null); setChatId(row.context_key.slice(5)); setView('all'); } else { setChatId(''); setDetail(null); setComposeId(row.draft_id); } }}>{row.subject || 'Без темы'} · {row.recipient || 'Адресат не указан'}</button>)}{localDraftIds.filter(id => !draftList.some(row => row.draft_id === id)).map(id => <button key={id} onClick={() => { setChatId(''); setDetail(null); setComposeId(id); setCopyContent(undefined); }}>Локальное восстановление</button>)}{draftNext !== null && <button onClick={() => void moreDrafts()}>Показать ещё черновики</button>}</div>}
      <div className="list-heading"><span>{showDrafts?'Черновики':section === 'inbox' ? 'Входящие' : 'Диалоги'}</span><button className={`icon-button ${busy === 'sync' ? 'spinning' : ''}`} onClick={() => void sync()} disabled={!account?.credential_available || !canRead || !!busy || syncPending===accountId} title="Обновить почту" aria-label="Обновить почту"><Icon name="refresh" size={18} /></button></div>
      {(account?.error||syncProblem?.account===accountId)&&<small className="connection-status" role="status">Не удалось обновить почту. Сохранённая история доступна.</small>}
      {syncPending===accountId&&<div className="sync-result" role="status"><small>Результат обновления проверяется; повторный запуск заблокирован.</small><button disabled={!!busy} onClick={()=>void verifySync()}>Проверить обновление</button></div>}{busy==='sync'&&<small role="status">Обновляем почту… Загруженные переписки доступны.</small>}<div className="chat-list" aria-busy={chatLoading}>
        {loading ? <div className="list-empty">{web ? 'Загружаем подключения…' : 'Подключаемся к локальному приложению…'}</div> : !account ? <div className="list-empty"><Icon name="mail" size={32} /><strong>Ваша почта, привычные чаты</strong><p>{web ? realRead?'Подключите разрешённый тестовый ящик. Включено только чтение.':'Создайте синтетический аккаунт. Настоящие почтовые ящики здесь не подключаются.' : 'Подключите тестовый ящик Яндекса или Mail.ru, чтобы увидеть настоящие письма.'}</p><button className="primary-button" disabled={!session} onClick={() => showForm('add')}>Подключить почту</button></div> : web&&permissions===null ? <div className="list-empty">Проверяем разрешения…</div> : web&&!canRead ? <div className="list-empty"><strong>Чтение не разрешено</strong><p>Включите доступ явно для этого тестового аккаунта.</p><button className="primary-button" onClick={()=>setAccessPanel('permissions')}>Настроить доступ</button></div> : chatLoading && !chats.length ? <div className="list-empty">Загружаем переписки…</div> : !chats.length ? <div className="list-empty"><Icon name={section === 'inbox' ? 'mail' : 'chat'} size={30} /><strong>{section === 'inbox' ? 'Пока нет входящих чатов' : 'Пока нет диалогов'}</strong><p>{section === 'inbox' ? 'Обновите почту. Здесь появятся контакты с письмами во входящих.' : 'Здесь появятся чаты с найденными исходящими письмами. Незагруженная история может содержать другие диалоги.'}</p></div> : chats.map(chat => <button className={`chat-row ${chat.id === chatId || chat.legacy_chat_ids?.includes(chatId) ? 'selected' : ''}`} key={chat.id} data-chat-id={chat.id} aria-current={chat.id===chatId||chat.legacy_chat_ids?.includes(chatId)?'true':undefined} onClick={() => openChat(chat)}><Avatar title={chat.title} group={chat.kind !== 'personal'} /><span className="chat-row-content"><span className="chat-row-top"><strong>{chat.title}</strong><time>{displayTime(chat.last_activity)}</time></span><span className="chat-row-bottom"><span>{chat.kind === 'group' ? 'Группа · ' : chat.kind === 'uncertain' ? 'Получатели не определены · ' : ''}{chat.last_message || 'Нет текстового предпросмотра'}</span></span></span></button>)}
      </div>
      <details className="sync-panel"><summary>Состояние почты</summary>{web&&realRead&&account?.coverage!=='complete'&&<p>История загружена не полностью. Показаны только доступные письма.</p>}{web ? realRead?<><strong>{realSending?'Почта · отправка включена':'Почта · чтение'}</strong><p>{mailCapabilities?.network_authorized?'Пароль проверяется при ручном чтении после разрешения доступа.':'Почтовая сеть выключена. Настоящие пароли не вводить до отдельного разрешения.'} {realSending?(mailCapabilities?.delivery_scope==='personal'?'Личная отправка включена с ограничением объёма и частоты.':'Отправка ограничена согласованными тестовыми адресатами.'):'Отправка выключена.'} История ограничена Входящими и Отправленными, до 50 писем на папку; архив не загружен.</p></>:<><strong>Синтетическая почта</strong>{permissions?.some(p=>p.purpose==='mail_send'&&p.enabled)&&<label>Тестовый результат<select aria-label="Тестовый результат отправки" value={scenarioMode||'accepted'} disabled={scenarioMode===null} onChange={event=>{const mode=event.target.value;setScenarioMode(null);void request<{mode:string}>(token,`${accountPath(accountId)}/synthetic-scenario`,{method:'PUT',body:JSON.stringify({mode})}).then(data=>setScenarioMode(data.mode)).catch(problem=>setError(errorText(problem)));}}><option value="accepted">Принято</option><option value="failed">Подтверждённый отказ</option><option value="uncertain">Результат неизвестен</option><option value="sent_uncertain">Неизвестное сохранение Sent</option></select></label>}<p>Отправка только синтетическая, при явных разрешениях. Черновики — на сервере. Обновление почты выполняется вручную. Показана только доступная история.</p></> : account ? <><div className="sync-line"><span className={`status-dot ${account.credential_available ? '' : 'locked'}`} /><span>{busy === 'sync' ? 'Получаем письма…' : !account.credential_available ? 'Для обновления нужен пароль' : account.freshness === 'stale' || account.coverage === 'stale' ? 'Данные требуют обновления' : account.last_sync ? `Обновлено ${displayTime(account.last_sync)}` : 'Ещё не синхронизировано'}</span></div>{!account.credential_available && <button className="text-button" onClick={() => showForm('unlock')}>Ввести пароль приложения</button>}<p>{account.coverage === 'complete' ? 'Входящие и Отправленные загружены полностью; архив и другие папки не загружены.' : 'История или тела части писем загружены не полностью. Старые письма, архив и другие папки могут быть не найдены.'}</p>{account.credential_available && account.coverage !== 'complete' && <button className="text-button" disabled={!!busy || account.limit >= 500} onClick={() => void sync(Math.min((account.limit || 50) + 50, 500))}>Загрузить больше истории</button>}</> : <><span className="status-dot" /> Только на этом устройстве</>}</details>
    </aside>
    <main className="conversation">
      {web&&sendMode&&bufferChoice===null&&<div className="recovery-choice-hint"><button onClick={()=>openSettings('recovery')}>Настроить восстановление текста в этом браузере</button><small>Необязательно. Подтверждённые черновики хранятся на сервере.</small></div>}
      {!web && !account && accountId && !loading && <><OfflineRecovery key={accountId} account={accountId} recovery={recovery} /><button onClick={() => { void Promise.all([loadAccounts(), request<Session>(token, '/session').then(setSession)]).catch(problem => setError(errorText(problem))); }}>Повторить подключение к приложению</button></>}
      {sendDiagnostics && <details open className="diagnostics-panel"><summary>Диагностика отправки</summary><pre>{JSON.stringify(sendDiagnostics, null, 2)}</pre><button onClick={() => { const url = URL.createObjectURL(new Blob([JSON.stringify(sendDiagnostics, null, 2)], { type: 'application/json' })); const a = document.createElement('a'); a.href = url; a.download = 'email-messenger-diagnostics.json'; a.click(); setTimeout(() => URL.revokeObjectURL(url), 0); }}>Скачать диагностику</button><button onClick={() => setSendDiagnostics(null)}>Закрыть диагностику</button></details>}
      {error && <ErrorNotice onClose={() => {setError('');dismissAccountError();}}>{error}</ErrorNotice>}
      {account?.error && !error && !dismissedConnectionAccounts.has(accountId) && <ErrorNotice onClose={dismissAccountError}>{account.error} Сохранённая история остаётся доступна.</ErrorNotice>}
      {detail ? <><header className="conversation-header"><button className="icon-button mobile-back" onClick={() => setChatId('')} aria-label="Вернуться к чатам"><Icon name="back" /></button><Avatar title={detail.chat.title} group={detail.chat.kind !== 'personal'} /><div className="conversation-title"><h2>{detail.chat.title}</h2><p>{detail.chat.kind === 'personal' ? 'Личная переписка' : detail.chat.kind === 'group' ? 'Групповая переписка' : 'Неопределённые получатели'}</p></div><span className="read-only-badge"><Icon name="lock" size={13} />{composerSession?.sending_enabled && detail.chat.kind === 'personal' ? 'Переписка' : 'Чтение'}</span></header>
        <div className="history-toolbar"><div className="view-switch" aria-label="Письма в чате"><button className={view === 'inbox' ? 'active' : ''} onClick={() => setView('inbox')}>Входящие</button><button className={view === 'all' ? 'active' : ''} onClick={() => setView('all')}>Вся доступная история</button></div></div>
        <div className="message-history">{detail.chat.kind !== 'personal' && <div className="group-note">{detail.chat.kind === 'group' ? 'Группы разделены консервативно по получателям и email-цепочке. Изменение состава может создать отдельный чат.' : 'Состав получателей не удалось достоверно определить. Письма изолированы и не добавляются в личные чаты.'}</div>}{detail.messages.length ? detail.messages.map(message => <MessageBubble envelope message={message} key={message.id} onLoadImages={web&&mailCapabilities?.remote_image_proxy&&message.html_document?()=>{const target=accountId;return request<{view:string;loaded:number;unavailable:number}>(token,`${accountPath(target)}/messages/${encodeURIComponent(message.id)}/images`,{method:'POST',body:JSON.stringify({consent:true})}).catch(problem=>{if(currentContext.current.accountId===target&&problem instanceof ApiError&&problem.status===403)updatePermissions([]);throw problem;});}:undefined} replyDisabled={!composeAllowed || !!busy || detail.chat.kind !== 'personal'} onReply={item => setReplyTarget({ ...item })} historyActive={!!composerSession?.automatic_sent_accounts?.includes(accountId)} onDiagnostics={id => { const targetAccount = accountId; void request(token, `${accountPath(targetAccount)}/sends/${id}/diagnostics`).then(data => { if (currentContext.current.accountId === targetAccount) setSendDiagnostics(data as object); }).catch(problem => setError(errorText(problem))); }} onCheckSent={id => void checkSent(id)} onPersistSent={web&&composerSession?.automatic_sent_accounts?.includes(accountId)?id=>void checkSent(id,'persist'):undefined} />) : <div className="history-hint">В этом представлении нет загруженных писем.</div>}<div ref={historyEnd} /></div>
        {!composeAllowed ? <p className="web-read-only">{realRead?'Для отправки включите разрешение аккаунта и почтовую сеть в настройках.':'Для отправки проверьте разрешения аккаунта.'}</p> : account && detail.chat.kind === 'personal' ? <div className="composer-area"><DurableComposer key={`${accountId}/${chatId}`} io={io} token={token} account={account} accounts={accounts} session={composerSession} detail={detail} reply={replyTarget} onCopy={copyDraft} onAccepted={() => { if (currentContext.current.accountId === accountId) { setView('all'); setRevision(v => v + 1); } }} /></div> : <p>Групповые переписки пока доступны только для чтения.</p>}
        </> : composeId && account && composeAllowed ? <div className="new-conversation"><button onClick={() => { setComposeId(null); setCopyContent(undefined); }}>Вернуться к перепискам</button><DurableComposer key={`${accountId}/${composeId}`} io={io} token={token} account={account} accounts={accounts} session={composerSession} draftId={composeId} initial={copyContent} onCopy={copyDraft} onAccepted={send => { if (currentContext.current.accountId === accountId) { setComposeId(null); setSection('dialogs'); setChatId(send.chat_id); setView('all'); setRevision(v => v + 1); } }} /></div> : chatId ? <section className="conversation-loading" aria-busy={detailLoading}><header className="conversation-header"><button className="icon-button mobile-back" aria-label="Вернуться к чатам" onClick={()=>setChatId('')}><Icon name="back"/></button><h2>{chats.find(row=>row.id===chatId)?.title||'Переписка'}</h2></header><div className="loading-body"><p role={detailLoading?'status':'alert'}>{detailLoading?'Загружаем письма…':'Не удалось открыть переписку'}</p>{detailLoading?<div className="message-skeleton" aria-hidden="true"><span/><span/><span/></div>:<button className="primary-button" onClick={()=>setRevision(value=>value+1)}>Попробовать снова</button>}</div></section> : <div className="welcome"><span className="welcome-kicker">КУВЕРТ</span><div className="welcome-symbol"><Icon name="chat" size={42} /></div><h2>Письма становятся диалогами</h2><p>Выберите чат слева — все личные письма контакта<br className="desktop-only" /> будут рядом, даже если у них разные темы.</p><div className="welcome-features"><span><Icon name="mail" size={17} />Ваш существующий ящик</span><span><Icon name="lock" size={17} />{web ? 'Изолированное пространство профиля' : 'Локальный почтовый кеш'}</span></div>{!accounts.length && <button className="primary-button" disabled={!session} onClick={() => showForm('add')}>Подключить тестовый ящик<Icon name="arrow" size={16} /></button>}<small className="welcome-footnote">{web ? 'Доступ пользователей разделён по профилям' : 'Локальная почта без обязательного входа в профиль'}</small></div>}
    </main>
    {settingsOpen&&<Dialog title="Настройки" closeLabel="Закрыть настройки" onClose={()=>setSettingsOpen(false)}><div className="settings-layout"><nav className="settings-nav" aria-label="Разделы настроек">{[['profile','Профиль'],['accounts','Почтовые аккаунты'],['security','Безопасность'],...(identity?.deviceRequest?[['devices','Устройства']]:[]),...(web?[['recovery','Данные и восстановление']]:[]),['appearance','Внешний вид']].map(([key,label])=><button key={key} aria-current={settingsSection===key?'page':undefined} onClick={()=>setSettingsSection(key)}>{label}</button>)}{mailCapabilities?.developer&&<button onClick={()=>{setSettingsOpen(false);setDeveloperOpen(true);}}>Разработчик</button>}</nav><div className="settings-content">{settingsSection==='appearance'&&<AppearanceSettings/>}{settingsSection==='profile'&&web&&<><h3>Мой профиль</h3><p>Независимый профиль Куверта · {identity?.status==='active'?'Активен':'Статус недоступен'}</p><a className="ui-button" href="/auth/account">Открыть профиль в Keycloak</a><details><summary>Диагностика профиля</summary><code>{identity?.profileId||web?.userId}</code><button onClick={identity?.refresh}>Обновить профиль</button></details></>}{settingsSection==='security'&&identity&&<SecuritySettings identity={identity}/>} {!web&&['profile','security'].includes(settingsSection)&&<><h3>{settingsSection==='security'?'Безопасность':'Локальный профиль'}</h3><p>Письма, черновики и почтовые пароли обрабатываются локальным Mail Core. Кеш пока не зашифрован приложением.</p>{onIdentitySettings&&<button className="ui-button" onClick={()=>{setSettingsOpen(false);onIdentitySettings('profile');}}>Открыть профиль и устройства</button>}</>} {settingsSection==='devices'&&identity?.deviceRequest&&<DeviceSettings request={identity.deviceRequest} onCurrentRevoked={identity.deviceRevoked||identity.logout} reauth={identity.reauth}/>} {settingsSection==='recovery'&&web&&<RecoverySettings owner={web.userId} account={accountId} recovery={recovery} choice={bufferChoice}/>} {settingsSection==='accounts'&&web&&<>{mailCapabilities?.personal_mail_available&&<PersonalMailSettings transport={web} onChanged={refreshMailPolicy}/>}<h3>Почтовые аккаунты</h3>{accounts.map(row=><button className="account-setting-row" key={row.id} onClick={()=>{selectAccount(row.id);setSettingsOpen(false);setAccessPanel('settings');}}>{row.email} · {row.provider} →</button>)}<button onClick={()=>{setSettingsOpen(false);setAccessPanel('connect');}}>Добавить почту</button></>}{settingsSection==='accounts'&&!web&&<><h3>Почтовые аккаунты</h3>{accounts.map(row=><button className="account-setting-row" key={row.id} onClick={()=>{selectAccount(row.id);setSettingsOpen(false);}}>{row.email} · {row.provider==='mailru'?'Mail.ru':'Яндекс'}</button>)}<button className="ui-button" onClick={()=>{setSettingsOpen(false);showForm('add');}}>Добавить почту</button>{account&&<button className="ui-button" onClick={()=>{setSettingsOpen(false);showForm('unlock');}}>Обновить доступ к выбранной почте</button>}</>}</div></div></Dialog>}
    {web&&developerOpen&&<DeveloperPanel transport={web} account={accountId} onAccount={selectAccount} onClose={()=>setDeveloperOpen(false)} onChanged={()=>{void web.request<WebMailCapabilities>('/capabilities').then(setMailCapabilities).catch(problem=>setError(errorText(problem)));const selected=accountId;if(selected)void web.request<{permissions:Permission[]}>(`${accountPath(selected)}/permissions`).then(d=>{if(currentContext.current.accountId===selected)updatePermissions(d.permissions);}).catch(problem=>{if(currentContext.current.accountId===selected)setError(errorText(problem));});}} onCleanup={()=>{setDeveloperOpen(false);void deleteAllDrafts();}}/>}
    {web&&accessPanel&&<WebAccountAccess key={`${accountId}/${accessPanel}`} transport={web} realRead={realRead} initialTab={accessPanel==='settings'?'general':'permissions'} onSync={()=>void sync()} onRefresh={()=>{void loadAccounts();refreshMailPolicy();setRevision(v=>v+1);}} account={accessPanel==='connect'?null:accountId} onClose={()=>setAccessPanel(null)} onPermissions={updatePermissions} onConnected={id=>{setAccessPanel(null);selectAccount(id);void loadAccounts().catch(problem=>setError(errorText(problem)));}} />}
    {!web && form && <Dialog title={form === 'unlock' ? 'Обновить доступ к почте' : 'Подключить почту'} closeLabel="Закрыть подключение" busy={!!busy} onClose={()=>{setForm(null);setPassword('');}}><div className="modal-icon"><Icon name="mail" size={28} /></div><p>Используйте отдельный тестовый ящик и пароль приложения для почтового клиента.</p><form onSubmit={event => void connect(event)}>{form === 'add' && <label>Провайдер<select aria-label="Почтовый провайдер" value={provider} onChange={event => setProvider(event.target.value)} disabled={!!busy}>{session?.providers?.map(item => <option key={item.id} value={item.id}>{item.title}</option>)}</select></label>}{form === 'add' ? <label>Электронная почта<input type="email" name="email" autoComplete="username" required autoFocus value={email} onChange={event => setEmail(event.target.value)} placeholder="test@example.test" disabled={!!busy} /></label> : <div className="unlock-address">{account?.email}</div>}<label>Пароль приложения<input type="password" name="application-password" autoComplete="off" required value={password} onChange={event => setPassword(event.target.value)} disabled={!!busy} autoFocus={form === 'unlock'} placeholder="Введите только здесь" /></label>{session?.secret_storage === 'keyring' ? <label className="checkbox-label"><input type="checkbox" checked={remember} onChange={event => setRemember(event.target.checked)} disabled={!!busy} />Сохранить в системном хранилище секретов</label> : <div className="security-note"><Icon name="lock" size={16} /><span>Пароль остаётся только в памяти процесса. После перезапуска введите его снова; почтовый кеш сохранится.</span></div>}{error && <ErrorNotice>{error}</ErrorNotice>}<button type="submit" className="primary-button" disabled={!!busy}>{busy ? 'Проверяем подключение…' : form === 'unlock' ? 'Подключиться' : 'Подключить и загрузить письма'}</button></form><small>Подключение читает почту; отправка выполняется отдельной кнопкой, если SMTP включён. Не используйте основной пароль аккаунта.</small></Dialog>}
  </div>;
}
