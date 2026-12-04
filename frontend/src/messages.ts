const messages: Record<string, string> = {
  qa_message_too_large: 'Письмо превышает более строгий лимит restricted QA.',
  outgoing_mime_too_large: 'Письмо превышает 15 МиБ после MIME-кодирования. Сократите содержимое.',
  draft_deleted: 'Черновик удалён. Ваш локальный текст можно сохранить отдельной копией.',
  empty_draft: 'В черновике пока нет пользовательского содержимого.',
  draft_revision_conflict: 'Черновик изменён в другой вкладке. Выберите вариант восстановления.',
  draft_context_exists: 'Для этого чата уже есть черновик. Откройте его в списке черновиков.',
  contact_attempt_active: 'У этого контакта есть непроверенная отправка. Сначала проверьте её результат.',
  draft_attempt_active: 'Предыдущая попытка ещё не проверена. Повторная отправка недоступна.',
  draft_completed: 'Это письмо уже отправлено. Откройте новый черновик.',
  draft_store_unavailable: 'Не удалось сохранить черновик. Отправка не начиналась.',
  sending_disabled: 'Отправка выключена при запуске приложения.',
  credentials_required: 'Для отправки подключите почтовый аккаунт.',
  invalid_address: 'Укажите один корректный адрес электронной почты.',
  invalid_recipient: 'Укажите один корректный адрес электронной почты.',
  topic_required: 'Укажите тему нового письма.',
  subject_required: 'Укажите тему нового письма.',
  body_required: 'Введите текст письма.',
  send_state_unavailable: 'Не удалось подтвердить отправку. Проверьте результат перед повторной попыткой.',
  reply_target_missing: 'Письмо для ответа недоступно. Выберите его заново.',
  ambiguous_reply_id: 'Цепочка неоднозначна. Выберите новую тему.',
};
export function errorText(error: unknown): string {
  if (typeof error === 'object' && error !== null && 'code' in error) {
    const code = String(error.code);
    if (messages[code]) return messages[code];
  }
  // Only ApiError constructs safe messages; never pass native exception.message.
  if (error instanceof Error && error.name === 'ApiError') return error.message;
  return 'Не удалось выполнить действие. Проверьте подключение и сохранённое состояние.';
}
