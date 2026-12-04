"""Bounded display projection only; never used to rewrite MIME or send sources."""
import base64
import html
from html.parser import HTMLParser
import re
import struct
from urllib.parse import urlsplit, unquote
from .mail_css import style, color
from .mail_measurement import MEASURER, MEASURER_HASH

MAX_HTML = 262144
MAX_IMAGE = 262144
MAX_IMAGES = 1048576
TAGS = set('center font p br div span b strong i em u s blockquote pre code ul ol li table thead tbody tfoot tr td th hr h1 h2 h3 h4 a img'.split())
VOID = {'br', 'hr', 'img'}
HIDDEN = {'script', 'style', 'iframe', 'object', 'embed', 'svg', 'math', 'template', 'noscript', 'form', 'head'}


def raster_uri(payload, mime):
    if len(payload) > MAX_IMAGE:
        return None
    width = height = 0
    if mime == 'image/png' and payload.startswith(b'\x89PNG\r\n\x1a\n') and len(payload) >= 24 and payload[12:16] == b'IHDR':
        width, height = struct.unpack('>II', payload[16:24])
    elif mime == 'image/jpeg' and payload.startswith(b'\xff\xd8'):
        at = 2
        while at + 4 < len(payload):
            if payload[at] != 255:
                break
            marker = payload[at + 1]
            at += 2
            if marker == 255:
                at -= 1
                continue
            size = int.from_bytes(payload[at:at + 2], 'big')
            if size < 2 or at + size > len(payload):
                break
            if marker in {192, 193, 194} and size >= 7:
                height, width = struct.unpack('>HH', payload[at + 3:at + 7])
                break
            at += size
    if not (0 < width <= 4096 and 0 < height <= 4096 and width * height <= 8000000):
        return None
    return 'data:' + mime + ';base64,' + base64.b64encode(payload).decode('ascii')


def content_id(value):
    value = str(value or '').strip().strip('<>')
    return value if re.fullmatch(r'[A-Za-z0-9._@+\-]{1,200}', value) else None


class Sanitizer(HTMLParser):
    def __init__(self, images, cid_rejections=None):
        super().__init__(convert_charrefs=True)
        self.images, self.parts, self.stack, self.hidden = images, [], [], []
        self.image_budget = MAX_IMAGES * 2
        self.cid_rejections = cid_rejections or {}
        self.remote_images = {}
        self.image_status = {}

    def handle_starttag(self, tag, attrs):
        if tag == "body":
            tag = "div"
        if self.hidden:
            if tag in HIDDEN:
                self.hidden.append(tag)
            return
        if tag in HIDDEN:
            self.hidden.append(tag)
            return
        if tag not in TAGS:
            return
        attrs = dict(attrs)
        safe = ''
        css = style(attrs.get('style') or '')
        if tag == 'img':
            width, height = attrs.get('width') or '', attrs.get('height') or ''
            if re.fullmatch(r'[0-9]{1,4}', height) and 1 <= int(height) <= 2048 and not any(part.startswith('height:') for part in css.split(';')):
                if re.fullmatch(r'[0-9]{1,4}', width) and 1 <= int(width) <= 2048:
                    css += (';' if css else '') + f'aspect-ratio:{int(width)}/{int(height)}'
                else:
                    css += (';' if css else '') + f'height:{int(height)}px'
        background = color(attrs.get('bgcolor') or '')
        if background and not any(part.startswith(('background:', 'background-color:')) for part in css.split(';')):
            css += (';' if css else '') + 'background-color:' + background
        if css:
            safe += ' style="' + html.escape(css, quote=True) + '"'
        if attrs.get('dir') in {'rtl', 'ltr', 'auto'}:
            safe += ' dir="' + attrs['dir'] + '"'
        if tag in {'table', 'td', 'th', 'div', 'font'}:
            for key in ('bgcolor', 'color'):
                value = color(attrs.get(key) or '')
                if value:
                    safe += f' {key}="{html.escape(value, quote=True)}"'
            if attrs.get('align') in {'left', 'center', 'right', 'justify'}:
                safe += ' align="' + attrs['align'] + '"'
            if attrs.get('valign') in {'top', 'middle', 'bottom', 'baseline'}:
                safe += ' valign="' + attrs['valign'] + '"'
        if tag == 'table':
            for key, maximum in [('cellpadding', 32), ('cellspacing', 32), ('border', 12)]:
                value = attrs.get(key) or ''
                if re.fullmatch(r'[0-9]{1,2}', value) and int(value) <= maximum:
                    safe += f' {key}="{int(value)}"'
        if tag in {'table', 'td', 'th', 'div', 'p', 'span', 'a'}:
            background_url = https_image_url(attrs.get('background') or '')
            for declaration in (attrs.get('style') or '').split(';'):
                match = re.fullmatch(r"\s*background(?:-image)?\s*:\s*url\(\s*(['\"]?)([^'\"\s()]+)\1\s*\)\s*", declaration, re.I)
                if match:
                    background_url = https_image_url(match[2])
            if background_url:
                if len(self.remote_images) < 8:
                    key = 'r' + str(len(self.remote_images))
                    self.remote_images[key] = {'url':background_url, 'kind':'background'}
                    safe += ' data-remote-background="' + key + '"'
                    self.image_status['remote'] = self.image_status.get('remote', 0) + 1
                else:
                    self.image_status['resource_limit'] = self.image_status.get('resource_limit', 0) + 1
        if tag == 'a':
            href = attrs.get('href') or ''
            try:
                url = urlsplit(href)
                valid = url.scheme in {'http', 'https'} and bool(url.hostname) and not url.username and not any(ord(c) < 33 for c in href)
            except ValueError:
                valid = False
            if valid:
                safe += ' href="' + html.escape(href, quote=True) + '" target="_blank" rel="noopener noreferrer" referrerpolicy="no-referrer"'
        if tag in {'table', 'td', 'th', 'img'}:
            width = attrs.get('width') or ''
            if not width:
                for declaration in (attrs.get('style') or '').split(';'):
                    match = re.fullmatch(r'\s*width\s*:\s*([0-9]{1,4})(px|%)?\s*', declaration, re.I)
                    if match:
                        width = match[1] + ('%' if match[2] == '%' else '')
            if re.fullmatch(r'[0-9]{1,4}%?', width):
                percent = width.endswith('%')
                number = int(width.rstrip('%'))
                if 1 <= number <= (100 if percent else 2048):
                    safe += f' width="{number}{"%" if percent else ""}"'
        if tag == 'img':
            height = attrs.get('height') or ''
            if re.fullmatch(r'[0-9]{1,4}', height) and 1 <= int(height) <= 2048:
                safe += f' height="{int(height)}"'
        if tag in {'td', 'th'}:
            for key in ('colspan', 'rowspan'):
                value = attrs.get(key) or ''
                if value.isdecimal() and 0 < int(value[:3]) <= 20 and len(value) <= 2:
                    safe += f' {key}="{int(value)}"'
        if tag == 'img':
            src = attrs.get('src') or ''
            decoded_cid = unquote(src[4:]) if src.lower().startswith('cid:') else ''
            cid = content_id(decoded_cid) if decoded_cid and not any(ord(c) < 33 or ord(c) > 126 for c in decoded_cid) else None
            uri = self.images.get(cid)
            if not uri or len(uri) > self.image_budget:
                url = https_image_url(src)
                key = 'r' + str(len(self.remote_images)) if url and len(self.remote_images) < 8 else None
                if key:
                    self.remote_images[key] = {'url':url, 'attributes':safe + ' alt="' + html.escape((attrs.get('alt') or '')[:200], quote=True) + '"'}
                reason = 'remote' if key else 'resource_limit' if url or uri else self.cid_rejections.get(cid, 'cid_missing') if cid else 'unavailable'
                self.image_status[reason] = self.image_status.get(reason, 0) + 1
                slot = ' data-remote-image="' + key + '"' if key else ''
                self.parts.append('<span' + slot + ' class="blocked-image" role="img" aria-label="Изображение заблокировано" title="Изображение заблокировано">▧</span>')
                return
            self.image_budget -= len(uri)
            self.image_status['embedded'] = self.image_status.get('embedded', 0) + 1
            safe += ' src="' + uri + '" alt="' + html.escape((attrs.get('alt') or '')[:200], quote=True) + '"'
        self.parts.append('<' + tag + safe + '>')
        if tag not in VOID:
            self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag == "body":
            tag = "div"
        if self.hidden:
            if tag == self.hidden[-1]:
                self.hidden.pop()
            return
        if tag in self.stack:
            while self.stack:
                current = self.stack.pop()
                self.parts.append('</' + current + '>')
                if current == tag:
                    break

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(html.escape(data))


def https_image_url(value):
    if len(value) > 2048 or any(ord(c) < 33 or ord(c) > 126 for c in value) or chr(92) in value:
        return None
    try:
        url = urlsplit(value)
        if url.scheme != 'https' or not url.hostname or url.username or url.password or url.fragment or url.port not in {None, 443}:
            return None
        if not re.fullmatch(r'[A-Za-z0-9.-]{1,253}', url.hostname) or '.' not in url.hostname:
            return None
        return value
    except ValueError:
        return None


def sanitize(source, images, *, remote_resources=None, image_status=None, cid_rejections=None):
    if len(source.encode('utf-8')) > MAX_HTML:
        return None
    parser = Sanitizer(images, cid_rejections)
    try:
        parser.feed(source)
        parser.close()
    except (ValueError, RecursionError):
        return None
    if remote_resources is not None:
        remote_resources.update(parser.remote_images)
    if image_status is not None:
        image_status.update(parser.image_status)
    return ''.join(parser.parts) + ''.join('</' + tag + '>' for tag in reversed(parser.stack))


class PlainProjection(HTMLParser):
    """HTML layout whitespace is not authored plain-text whitespace."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.pre = 0

    def line(self):
        if self.parts and not self.parts[-1].endswith('\n'):
            self.parts.append('\n')

    def handle_starttag(self, tag, attrs):
        if tag == "body":
            tag = "div"
        if tag in {'p', 'div', 'br', 'li', 'tr', 'blockquote', 'pre', 'h1', 'h2', 'h3', 'h4'}:
            self.line()
        if tag == 'pre':
            self.pre += 1

    def handle_endtag(self, tag):
        if tag == 'pre':
            self.pre = max(0, self.pre - 1)
        if tag in {'p', 'div', 'li', 'tr', 'blockquote', 'pre', 'h1', 'h2', 'h3', 'h4'}:
            self.line()
        if tag in {'td', 'th'}:
            self.parts.append('\t')

    def handle_data(self, data):
        if self.pre:
            self.parts.append(data.replace('\r\n', '\n').replace('\r', '\n'))
        else:
            text = re.sub(r'[ \t\r\n\f]+', ' ', data)
            if not self.parts or self.parts[-1].endswith(('\n', ' ')):
                text = text.lstrip(' ')
            if text:
                self.parts.append(text)


def plain_projection(safe_html):
    parser = PlainProjection()
    parser.feed(safe_html)
    return ''.join(parser.parts).strip('\n')

HTML_STYLE_HASH = 'sha256-StVTDSLWglYIVFhsqCpiflmwx41gATsSr/KBOZwa4Kw='

DOCUMENT_STYLE = '\n:root{color-scheme:light}body{margin:12px;font:15px/1.5 system-ui,sans-serif;color:#18252e;background:#fff;overflow-wrap:break-word}table{table-layout:auto;max-width:none}td,th{overflow-wrap:normal;word-break:normal}p{margin:0 0 .75em}.blocked-image{display:inline-block;width:18px;height:18px;line-height:18px;text-align:center;vertical-align:middle;font-size:13px;color:#607580;background:#edf2f4;border-radius:2px}img{max-width:100%;height:auto}pre{white-space:pre-wrap;tab-size:4}blockquote{margin:8px 0;padding-left:12px;border-left:3px solid #708a93}a{color:#0868c9}\n'

DOCUMENT_POLICY = f"default-src 'none'; script-src '{MEASURER_HASH}'; script-src-attr 'none'; connect-src 'none'; img-src data:; style-src 'unsafe-inline'; font-src 'none'; media-src 'none'; frame-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'; sandbox allow-scripts; frame-ancestors 'self'"


DISPLAY_NOTICE = 'HTML письма слишком сложный для безопасного просмотра. Выберите обычный текст.'


def display_allowed(content):
    if len(content) > 3 * 1024 * 1024 or len(content.encode('utf-8')) > 3 * 1024 * 1024:
        return False
    count = depth = 0
    forbidden = HIDDEN | {'meta', 'base', 'link', 'body', 'html'}
    for match in re.finditer(r'<\/?([a-z][a-z0-9]*)\b[^>]*>', content, re.I):
        tag = match[1].lower()
        if tag in forbidden:
            return False
        if match[0].startswith('</'):
            depth = max(0, depth - 1)
        else:
            count += 1
            if tag not in VOID:
                depth += 1
            if count > 4096 or depth > 64:
                return False
    return True


def document(content, theme='light', measurement=''):
    theme = 'dark' if theme == 'dark' else 'light'
    identifier = measurement if isinstance(measurement, str) and re.fullmatch(r'[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}', measurement) else ''
    content = content if display_allowed(content) else '<p>' + DISPLAY_NOTICE + '</p>'
    script = '<script>' + MEASURER + '</script>' if identifier else ''
    return ('<!doctype html><html lang="ru" data-theme="' + theme + '"><head><meta charset="utf-8">'
            '<meta name="referrer" content="no-referrer"><meta name="kuvert-measurement" content="' + identifier + '">'
            '<style>' + DOCUMENT_STYLE + '</style></head><body><div id="kuvert-mail-content" style="display:flow-root">' + content + '</div>' + script + '</body></html>')
