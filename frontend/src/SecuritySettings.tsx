import {useEffect, useState} from 'react';
import type {IdentityActions} from './ui';
import {sessionStartedLabel} from './helpers';

type SessionRow = {id: string; current: boolean; created: unknown; expires: number};
const revokeConfirmation = 'Завершить все сессии профиля, включая текущую? Для продолжения потребуется вход. Локальные письма на других устройствах не удалятся.';

export default function SecuritySettings({identity}: {identity: IdentityActions}) {
  const [rows, setRows] = useState<SessionRow[]>([]);
  const [error, setError] = useState('');

  useEffect(() => {
    const controller = new AbortController();
    void fetch('/auth/sessions', {
      credentials: 'same-origin',
      cache: 'no-store',
      headers: {'X-EM-Session': identity.sessionId},
      signal: controller.signal,
    }).then(async response => {
      if (!response.ok) throw new Error();
      const data = await response.json();
      if (!controller.signal.aborted) setRows(data.sessions);
    }).catch(() => {
      if (!controller.signal.aborted) setError('Не удалось проверить активные сессии.');
    });
    return () => controller.abort();
  }, [identity.sessionId]);

  return <section className="settings-content">
    <h3>Безопасность</h3>
    <p>Вход подтверждён MFA. {identity.remembered ? 'Запомненный вход включён.' : 'Долгосрочный вход не включён.'}</p>
    <h4>Активные сессии</h4>
    {error && <p role="alert">{error}</p>}
    {rows.map(row => <p key={row.id}>
      {row.current ? 'Этот браузер' : 'Другая сессия'} · {sessionStartedLabel(row.created)}
    </p>)}
    <div className="button-row">
      <a className="ui-button" href={identity.reauth}>Подтвердить вход заново</a>
      <a className="ui-button" href="/auth/account">MFA и восстановление</a>
      <button className="destructive" onClick={() => {
        if (window.confirm(revokeConfirmation)) identity.revoke();
      }}>Отозвать все мои сессии</button>
    </div>
    <small>Отзыв завершает разрешённый доступ. Локальные данные на других устройствах не удаляются удалённо.</small>
  </section>;
}
