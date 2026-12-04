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


export function messageBodyText(message: { body: string; body_state?: string; size_bytes?: number | null }): string {
  if (message.body_state === 'metadata_only') {
    return `Тело письма не загружено${message.size_bytes ? ` (${fileSize(message.size_bytes)})` : ''}. Письмо больше 10 MiB; доступны заголовки. Загрузка содержимого пока недоступна.`;
  }
  return message.body || 'Текстовая часть письма отсутствует.';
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
