import {useLayoutEffect,useMemo,useRef,useState} from 'react';
import {acceptMailMeasurement,htmlDisplayAllowed,mailHtmlDocument,MAIL_DISPLAY_NOTICE,MAIL_MAX_HEIGHT,MAIL_PREVIEW_HEIGHT} from './helpers';

/** Opaque child only reports dimensions; this component never reads its DOM. */
export default function MailHtmlViewer({content,documentUrl,theme,view,subject}:{content:string;documentUrl:string|null;theme:'light'|'dark';view:string;subject:string}) {
  const frame=useRef<HTMLIFrameElement>(null);
  const measurement=useMemo(()=>crypto.randomUUID(),[content,documentUrl,theme,view]);
  const [size,setSize]=useState<{id:string;height:number}|null>(null);
  const [collapsed,setCollapsed]=useState(false);
  const [fallback,setFallback]=useState('');
  const height=size?.id===measurement?size.height:null;
  const allowed=useMemo(()=>htmlDisplayAllowed(content),[content]);
  const safeUrl=documentUrl&&/^\/mail\/accounts\/[A-Za-z0-9_-]{1,128}\/messages\/[A-Za-z0-9_-]{1,128}\/html$/.test(documentUrl)?documentUrl:null;
  const srcdoc=useMemo(()=>safeUrl?undefined:mailHtmlDocument(content,theme,measurement),[safeUrl,content,theme,measurement]);
  const query=new URLSearchParams({theme,measure:measurement});
  if(/^[a-f0-9-]{36}$/.test(view))query.set('view',view);
  const source=safeUrl?`${safeUrl}?${query}`:undefined;
  useLayoutEffect(()=>{
    setFallback('');
    if(!allowed)return;
    const timeout=setTimeout(()=>setFallback(measurement),3000);
    function receive(event:MessageEvent){
      const value=acceptMailMeasurement(event,frame.current?.contentWindow,measurement);
      if(!value)return;
      clearTimeout(timeout);
      setFallback('');
      setSize(previous=>previous?.id===measurement&&previous.height===value.height?previous:{id:measurement,height:value.height});
    }
    window.addEventListener('message',receive);
    return()=>{clearTimeout(timeout);window.removeEventListener('message',receive);};
  },[measurement,allowed]);
  if(!allowed)return <div className="mail-html-viewer"><p role="status">{MAIL_DISPLAY_NOTICE}</p></div>;
  const limited=height!==null&&height>MAIL_MAX_HEIGHT;
  return <div className="mail-html-viewer" data-sizing={height!==null?'measured':fallback===measurement?'fallback':'waiting'}>
    <iframe ref={frame} key={measurement} className={`mail-html${collapsed?' is-collapsed':''}`} title={`HTML письма: ${subject||'Без темы'}`} sandbox="allow-scripts" referrerPolicy="no-referrer" src={source} srcDoc={source?undefined:srcdoc} style={collapsed?{height:MAIL_PREVIEW_HEIGHT}:height!==null?{height:Math.min(height+2,MAIL_MAX_HEIGHT)}:undefined}/>
    {!collapsed&&limited&&<small role="status">Автовысота ограничена для безопасности. Остальная часть доступна прокруткой внутри письма или как обычный текст.</small>}
    {!collapsed&&height===null&&fallback===measurement&&<small role="status">Автоматическая высота недоступна. Прокрутка внутри письма сохранена; доступен обычный текст.</small>}
    <div className="mail-viewer-actions"><button aria-expanded={!collapsed} onClick={()=>setCollapsed(value=>!value)} title={collapsed?'Развернуть письмо':'Свернуть письмо'}><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" aria-hidden="true"><path d={collapsed?'m6 9 6 6 6-6':'m6 15 6-6 6 6'}/></svg>{collapsed?'Развернуть':'Свернуть'}</button></div>
  </div>;
}
