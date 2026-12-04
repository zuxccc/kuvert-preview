import { useEffect, useState } from 'react';
import {localRecovery} from './recovery';
import type {RecoveryStore} from './recovery';
import type { RecoveryRecord } from './recovery';
/** Read-only recovery when the API is offline but the application shell is available. */
export default function OfflineRecovery({ account,recovery=localRecovery }: { account: string;recovery?:RecoveryStore }) {
  const [rows, setRows] = useState<RecoveryRecord[]>([]);
  const [selected, setSelected] = useState<RecoveryRecord | null>(null);
  useEffect(() => { let alive = true; void recovery.recoveries(account).then(value => { if (alive) setRows(value); }).catch(() => undefined); return () => { alive = false; }; }, [account,recovery]);
  if (!rows.length) return null;
  return <section className="offline-recovery"><h2>Локальное восстановление</h2><p>Приложение недоступно. Локальный текст можно прочитать и скопировать; отправка не выполняется.</p>{rows.map(row => <button key={row.key} onClick={() => setSelected(row)}>Открыть локальную версию</button>)}{selected && <><p>{selected.content.recipient_text}</p><p>{selected.content.subject}</p><textarea aria-label="Локальный сохранённый текст" readOnly value={selected.content.body} />{selected.request && <p>Результат отправки не проверен. Не отправляйте письмо повторно.</p>}</>}</section>;
}
