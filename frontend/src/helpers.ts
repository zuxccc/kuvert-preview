export function initials(name: string): string {
  const words = name.trim().split(/\s+/).filter(Boolean);
  return words.length ? words.slice(0, 2).map(part => Array.from(part)[0]).join('').toLocaleUpperCase('ru') : '?';
}
export function displayTime(date: string | null | undefined, full = false): string {
  if (!date || Number.isNaN(new Date(date).getTime())) return 'Дата неизвестна';
  return new Intl.DateTimeFormat('ru-RU', full ? { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' } : { hour: '2-digit', minute: '2-digit' }).format(new Date(date));
}
export function fileSize(bytes: number): string {
  return bytes < 1024 ? `${bytes} Б` : bytes < 1048576 ? `${Math.ceil(bytes / 1024)} КБ` : `${(bytes / 1048576).toFixed(1)} МБ`;
}


export function messageBodyText(message: { body: string; display_body?: string; body_state?: string; size_bytes?: number | null }): string {
  if (message.body_state === 'metadata_only') {
    return `Тело письма не загружено${message.size_bytes ? ` (${fileSize(message.size_bytes)})` : ''}. Письмо больше 10 MiB; доступны заголовки. Загрузка содержимого пока недоступна.`;
  }
  return (message.display_body ?? message.body).replace(/\r\n?/g, '\n') || 'Текстовая часть письма отсутствует.';
}

/** Display sanity only, never session authorization or a substitute authentication time. */
export function sessionStartedLabel(created: unknown, now = Date.now()): string {
  // This product has no pre-2000 sessions. Reject epoch fixtures, milliseconds and future garbage.
  const earliest = Date.UTC(2000, 0, 1) / 1000;
  if (typeof created !== 'number' || !Number.isFinite(created) || created < earliest || created * 1000 > now + 300000) {
    return 'Дата входа недоступна';
  }
  return `вход ${new Date(created * 1000).toLocaleString('ru-RU')}`;
}

// Mirrored in backend/mail_measurement.py; exact source and hash are tested.
export const MAIL_MEASURER = `(() => {
  'use strict';
  const id = document.querySelector('meta[name="kuvert-measurement"]')?.content;
  const root = document.getElementById('kuvert-mail-content');
  if (!/^[a-f0-9-]{36}$/.test(id || '') || !root || !window.ResizeObserver || window.parent === window) return;
  let queued = false, previous = '', reports = 0, previousWidth = 0, lastReport = 0, stopped = false;
  const observer = new ResizeObserver(schedule);
  function schedule() {
    if (!queued && !stopped) { queued = true; requestAnimationFrame(measure); }
  }
  function measure() {
    queued = false;
    if (stopped) return;
    let height = Math.max(1, Math.min(1000000, Math.ceil(Math.max(root.scrollHeight, root.getBoundingClientRect().height)) + 24));
    const width = Math.max(1, Math.min(100000, Math.ceil(root.scrollWidth) + 24));
    const next = height + ':' + width;
    if (next === previous) return;
    previous = next;
    const now = performance.now();
    if (width !== previousWidth || now - lastReport > 1000) reports = 0;
    previousWidth = width; lastReport = now;
    if (++reports > 128) { height = 1000000; stopped = true; observer.disconnect(); }
    window.parent.postMessage({id, height, width}, '*');
  }
  observer.observe(root);
  root.addEventListener('load', schedule, true);
  schedule();
})();
`;
export const MAIL_MEASURER_HASH = "sha256-MOIri8Ncgo/SWnmRqEIL75IFdI9vBc3lB99nVrPG8Ww=";
export const MAIL_MAX_HEIGHT = 16000;
export const MAIL_PREVIEW_HEIGHT = 180;
export const MAIL_DISPLAY_NOTICE = 'HTML письма слишком сложный для безопасного просмотра. Выберите обычный текст.';
export function htmlDisplayAllowed(content:string):boolean {
  if(content.length>3*1024*1024||new TextEncoder().encode(content).length>3*1024*1024)return false;
  const voids=new Set(['br','hr','img']);let count=0,depth=0;
  for(const match of content.matchAll(/<\/?([a-z][a-z0-9]*)\b[^>]*>/gi)){
    const tag=match[1].toLowerCase();
    if(['script','style','iframe','object','embed','svg','math','template','noscript','form','head','meta','base','link','body','html'].includes(tag))return false;
    if(match[0].startsWith('</'))depth=Math.max(0,depth-1);
    else{if(++count>4096)return false;if(!voids.has(tag)&&++depth>64)return false;}
  }
  return true;
}
export function validMeasurementId(id:string):boolean {return /^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$/.test(id);}
export function acceptMailMeasurement(event:{source:unknown;origin:string;data:unknown},source:unknown,id:string):{height:number;width:number}|null {
  if(!source||event.source!==source||event.origin!=='null'||!validMeasurementId(id))return null;
  const data=event.data;
  if(!data||typeof data!=='object'||Array.isArray(data)||Object.keys(data).length!==3)return null;
  const value=data as Record<string,unknown>;
  if(value.id!==id||typeof value.height!=='number'||typeof value.width!=='number'||!Number.isInteger(value.height)||!Number.isInteger(value.width)||value.height<1||value.height>1000000||value.width<1||value.width>100000)return null;
  return {height:value.height,width:value.width};
}
export function mailHtmlDocument(content: string, theme: 'light'|'dark' = 'light', measurement = ''): string {
  content=htmlDisplayAllowed(content)?content:'<p>'+MAIL_DISPLAY_NOTICE+'</p>';
  // Display-only compatibility for projections saved before compact placeholders.
  content=content.replaceAll('<span>[Изображение заблокировано]</span>','<span class="blocked-image" role="img" aria-label="Изображение заблокировано" title="Изображение заблокировано">▧</span>');
  const id=validMeasurementId(measurement)?measurement:'';
  const policy = `default-src 'none'; script-src '${MAIL_MEASURER_HASH}'; script-src-attr 'none'; connect-src 'none'; img-src data:; style-src 'unsafe-inline'; font-src 'none'; media-src 'none'; frame-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'`;
  return `<!doctype html><html lang="ru" data-theme="${theme==='dark'?'dark':'light'}"><head><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="${policy}"><meta name="referrer" content="no-referrer"><meta name="kuvert-measurement" content="${id}"><style>
:root{color-scheme:light}body{margin:12px;font:15px/1.5 system-ui,sans-serif;color:#18252e;background:#fff;overflow-wrap:break-word}table{table-layout:auto;max-width:none}td,th{overflow-wrap:normal;word-break:normal}p{margin:0 0 .75em}.blocked-image{display:inline-block;width:18px;height:18px;line-height:18px;text-align:center;vertical-align:middle;font-size:13px;color:#607580;background:#edf2f4;border-radius:2px}img{max-width:100%;height:auto}pre{white-space:pre-wrap;tab-size:4}blockquote{margin:8px 0;padding-left:12px;border-left:3px solid #708a93}a{color:#0868c9}
</style></head><body><div id="kuvert-mail-content" style="display:flow-root">${content}</div>${id?'<script>'+MAIL_MEASURER+'</script>':''}</body></html>`;
}
