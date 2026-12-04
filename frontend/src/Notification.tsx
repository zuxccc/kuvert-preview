import type {ReactNode} from 'react';

export type NoticeTone = 'info' | 'success' | 'warning' | 'error';
const titles: Record<NoticeTone, string> = {
  info: 'Информация',
  success: 'Готово',
  warning: 'Требуется внимание',
  error: 'Не удалось выполнить действие',
};

type NotificationProps = {
  tone?: NoticeTone;
  title?: string;
  children: ReactNode;
  onDismiss?: () => void;
  dismissLabel?: string;
};

/** Presentation only: no timers or automatic retries. */
export default function Notification({
  tone = 'info', title, children, onDismiss, dismissLabel = 'Закрыть уведомление',
}: NotificationProps) {
  return <section className={`system-notice notice-${tone}`} role={tone === 'error' || tone === 'warning' ? 'alert' : 'status'}>
    <svg className="notice-icon" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      {tone === 'warning' ? <>
        <path d="m12 3 10 18H2Z"/><path d="M12 9v5m0 3h.01"/>
      </> : <>
        <circle cx="12" cy="12" r="9"/>
        {tone === 'success' ? <path d="m7 12 3 3 7-7"/> : tone === 'error' ? <path d="m9 9 6 6m0-6-6 6"/> : <path d="M12 11v6m0-10h.01"/>}
      </>}
    </svg>
    <div className="notice-copy"><strong>{title || titles[tone]}</strong><div>{children}</div></div>
    {onDismiss && <button className="icon-button notice-dismiss" aria-label={dismissLabel} onClick={onDismiss}>
      <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9" aria-hidden="true"><path d="m6 6 12 12M18 6 6 18"/></svg>
    </button>}
  </section>;
}
