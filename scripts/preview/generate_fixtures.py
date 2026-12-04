"""Deterministic synthetic MIME/CID projection for screenshots; no mailbox or disk DB."""
import binascii
from email.message import EmailMessage
import json
from pathlib import Path
import struct
import zlib

from backend.normalize import normalize


def png(red, green, blue):
    def chunk(kind, value):
        return struct.pack('>I', len(value)) + kind + value + struct.pack('>I', binascii.crc32(kind + value) & 0xffffffff)
    rows = bytearray()
    for y in range(40):
        rows.append(0)
        for x in range(64):
            border = 11 <= x <= 52 and (y in {9, 10, 29, 30} or x in {11, 12, 51, 52} and 9 <= y <= 30)
            fold = 12 <= x <= 51 and abs(y - (22 - abs(x - 32) * .6)) < 1
            rows.extend((245, 255, 252) if border or fold else (red, green, blue))
    return b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', 64, 40, 8, 2, 0, 0, 0)) + chunk(b'IDAT', zlib.compress(rows)) + chunk(b'IEND', b'')


def projection():
    mail = EmailMessage()
    mail['From'] = 'Студия Север <studio@example.test>'
    mail['To'] = 'Алексей <alex@example.test>'
    mail['Subject'] = 'Декабрь: небольшие открытия'
    mail.set_content('Декабрь: небольшие открытия. Обновления студии и программа встречи. Все данные вымышлены.')
    mail.add_alternative('''<table width="640" cellspacing="0" cellpadding="0" style="width:640px;max-width:640px;background-color:#ffffff;border-collapse:collapse;font-family:Arial,sans-serif">
<tr><td style="padding:24px;background-color:#264d59;color:#ffffff"><img src="cid:mark" width="64" height="40" alt="Синтетическая эмблема студии"><h2 style="font-size:26px;margin:12px 0 0">Декабрь: небольшие открытия</h2><p style="color:#e0eeee">Идеи, встречи и письма, которые хочется сохранить.</p></td></tr>
<tr><td style="padding:24px;color:#213b44"><h3>Встречаемся в четверг</h3><p>Обсудим новые проекты и обменяемся заметками. Программа ниже — всё важное в одном письме.</p>
<table width="100%" cellspacing="0" cellpadding="12" style="border-collapse:collapse;background-color:#eef5f4"><tr><th align="left">Время</th><th align="left">Что запланировано</th></tr><tr><td>11:00</td><td>Знакомство и короткие истории</td></tr><tr><td>11:30</td><td>Обсуждение идей и следующий шаг</td></tr></table>
<blockquote>Хорошая переписка помогает увидеть общую картину.</blockquote><p>Ответьте на это письмо, если хотите предложить тему встречи.</p><p style="font-size:12px;color:#617982">Это полностью синтетическая рассылка для демонстрации интерфейса Куверта.</p></td></tr></table>''', subtype='html')
    mail.get_payload()[1].add_related(png(85, 179, 157), maintype='image', subtype='png', cid='<mark>')
    message = normalize(mail.as_bytes(), 'alex@example.test', 'INBOX', '1', '1', [], 'inbox')
    return {'html': message.html_body, 'body': message.body, 'image_status': message.image_status}


if __name__ == '__main__':
    target = Path(__file__).resolve().parents[2] / 'frontend/tests/fixtures/jury-newsletter.safe.json'
    target.write_text(json.dumps(projection(), ensure_ascii=False, indent=2) + '\n')
