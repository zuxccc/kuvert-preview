"""Opt-in relay-side image fetch. NOT safe IP anonymity on the user's own host.

No launcher enables this automatically. Deployment must independently confirm that
this component's network identity is separate from the user's. Synthetic injection
is supported for tests; all normal local Web/Desktop runtimes leave it absent.
"""
import http.client
import html
from html.parser import HTMLParser
import re
import ssl
import threading
import time
from urllib.parse import urlsplit
from uuid import uuid4
from .auth.oidc import AuthFailure
from .mail_access.real_read import ImapEgress
from .mail_access.probe_budget import ProbeBudget
from .mail_html import MAX_IMAGE, MAX_IMAGES, raster_uri, https_image_url, VOID


class ImageFailure(Exception):
    pass


def fetch_https_image(url, checkpoint):
    if not https_image_url(url):
        raise ImageFailure('image_url_forbidden')
    parsed = urlsplit(url)
    host = parsed.hostname
    egress = ImapEgress()
    egress.endpoints = frozenset({(host, 443)})

    class HeaderBudget:
        def __init__(self, stream):
            self.stream, self.remaining = stream, 32768
        def readline(self, size=-1):
            value = self.stream.readline(min(size, 8193) if size >= 0 else 8193)
            self.remaining -= len(value)
            if len(value) > 8192 or self.remaining < 0:
                raise ImageFailure('image_header_limit')
            return value
        def __getattr__(self, name):
            return getattr(self.stream, name)

    class BudgetSocket:
        def __init__(self, wire):
            self.wire = wire
        def makefile(self, *args, **kwargs):
            return HeaderBudget(self.wire.makefile(*args, **kwargs))
        def __getattr__(self, name):
            return getattr(self.wire, name)

    class Pinned(http.client.HTTPSConnection):
        def connect(self):
            self.sock = BudgetSocket(egress.socket(host, 443, ssl.create_default_context(), checkpoint))

    connection = Pinned(host, port=443, timeout=10)
    connection.set_debuglevel(0)
    try:
        checkpoint()
        connection.request('GET', (parsed.path or '/') + ('?' + parsed.query if parsed.query else ''), headers={
            'Accept':'image/png,image/jpeg', 'Accept-Encoding':'identity', 'User-Agent':'Kuvert-ImageRelay/1', 'Connection':'close',
        })
        response = connection.getresponse()
        checkpoint()
        # Never follow redirects, forward Cookie/Authorization/Referer or decompress.
        if response.status != 200 or response.getheader('Content-Encoding', 'identity').lower() != 'identity':
            raise ImageFailure('image_response_rejected')
        mime = response.getheader('Content-Type', '').split(';')[0].strip().lower()
        if mime not in {'image/png', 'image/jpeg'}:
            raise ImageFailure('image_type_rejected')
        size = response.getheader('Content-Length')
        if size is not None and (not size.isdecimal() or int(size) > MAX_IMAGE):
            raise ImageFailure('image_resource_limit')
        payload = bytearray()
        while len(payload) <= MAX_IMAGE:
            checkpoint()
            chunk = response.read(min(16384, MAX_IMAGE + 1 - len(payload)))
            if not chunk:
                break
            payload.extend(chunk)
        if len(payload) > MAX_IMAGE:
            raise ImageFailure('image_resource_limit')
        return bytes(payload), mime
    except AuthFailure as failure:
        if failure.code in {'mail_dns_forbidden', 'mail_endpoint_forbidden', 'mail_tls_required'}:
            raise ImageFailure('image_egress_forbidden') from None
        raise
    finally:
        connection.close()


class ResolvedImages(HTMLParser):
    """Materialize approved data URIs into the original passive layout once/key."""
    def __init__(self, resources, uris):
        super().__init__(convert_charrefs=True)
        self.resources, self.uris = resources, uris
        self.parts, self.seen, self.skip = [], set(), False

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        image = attrs.get('data-remote-image')
        background = attrs.get('data-remote-background')
        if tag == 'span' and image in self.uris and image not in self.seen:
            self.seen.add(image)
            self.parts.append('<img src="' + self.uris[image] + '"' + self.resources[image].get('attributes', '') + '>')
            self.skip = True
            return
        if background in self.uris and background not in self.seen:
            self.seen.add(background)
            attrs.pop('data-remote-background')
            attrs['style'] = (attrs.get('style') or '') + ';background-image:url(' + self.uris[background] + ')'
        self.parts.append('<' + tag + ''.join(' ' + key + '="' + html.escape(value or '', quote=True) + '"' for key, value in attrs.items()) + '>')

    def handle_endtag(self, tag):
        if self.skip and tag == 'span':
            self.skip = False
            return
        if tag not in VOID:
            self.parts.append('</' + tag + '>')

    def handle_data(self, value):
        if not self.skip:
            self.parts.append(html.escape(value))


class ImageProxy:
    def __init__(self, *, separate_network_confirmed=False, fetcher=fetch_https_image):
        if not separate_network_confirmed:
            raise ValueError('Separate approved relay deployment required; localhost does not hide user IP')
        self.fetcher = fetcher
        self.lock = threading.RLock()
        self.slots = threading.BoundedSemaphore(2)
        self.views = {}
        self.admissions = {}
        self.closed = False

    def close(self):
        with self.lock:
            self.closed = True
            self.views.clear()
            self.admissions.clear()

    def clean(self):
        now = time.monotonic()
        self.views = {key:value for key, value in self.views.items() if value['expires'] > now}
        self.admissions = {key:[t for t in values if t > now - 60] for key, values in self.admissions.items() if any(t > now - 60 for t in values)}

    def render(self, lease, message_id, message, checkpoint):
        owner = lease.user_id
        with self.lock:
            self.clean()
            if self.closed:
                raise AuthFailure("image_proxy_unavailable", 503)
            recent = self.admissions.get(owner, [])
            if len(recent) >= 5 or not self.slots.acquire(blocking=False):
                raise AuthFailure('image_request_limited', 429)
            self.admissions[owner] = [*recent, time.monotonic()]
        try:
            content = message['html_body']
            remaining = MAX_IMAGES * 2 - sum(len(value) for value in re.findall(r'src="(data:image/[^\"]+)"', content))
            loaded, failures = 0, 0
            fetched, uris = {}, {}
            with ProbeBudget(20) as budget:
                def allowed():
                    budget.check()
                    checkpoint()
                for key, resource in list(message.get('remote_images', {}).items())[:8]:
                    allowed()
                    if not re.fullmatch(r'r[0-7]', key) or not https_image_url(resource.get('url', '')):
                        failures += 1
                        continue
                    try:
                        if resource['url'] not in fetched:
                            fetched[resource['url']] = self.fetcher(resource['url'], allowed)
                        payload, mime = fetched[resource['url']]
                        uri = raster_uri(payload, mime)
                        if not uri or len(uri) > remaining:
                            raise ImageFailure('image_resource_limit')
                        allowed()
                        uris[key] = uri
                        remaining -= len(uri)
                    except AuthFailure:
                        raise
                    except Exception:
                        failures += 1  # no exception/URL logging, no automatic retry
            projection = ResolvedImages(message.get('remote_images', {}), uris)
            projection.feed(content)
            projection.close()
            loaded = len(projection.seen)
            content = ''.join(projection.parts)
            checkpoint()
            if not loaded:
                raise AuthFailure('images_unavailable', 502)
            view = str(uuid4())
            with self.lock:
                self.clean()
                if self.closed:
                    raise AuthFailure("image_proxy_unavailable", 503)
                # Display-only cache: <=4 views/owner and <=32MiB process-wide.
                own = [key for key, entry in self.views.items() if entry['lease'].user_id == owner]
                for old in own[:-3]:
                    self.views.pop(old)
                size = len(content.encode())
                if sum(entry['size'] for entry in self.views.values()) + size > 32 * 1024 * 1024:
                    raise AuthFailure('image_request_limited', 429)
                self.views[view] = {'lease':lease, 'message':message_id, 'html':content, 'size':size, 'expires':time.monotonic()+300}
            return {'view':view, 'loaded':loaded, 'unavailable':failures}
        finally:
            self.slots.release()

    def lookup(self, view, principal, account_id, message_id, guard):
        with self.lock:
            self.clean()
            entry = self.views.get(view)
            if entry is None or (entry['lease'].user_id, entry['lease'].session_id, entry['lease'].account_id, entry['message']) != (principal.user_id, principal.session_id, account_id, message_id):
                raise AuthFailure('resource_not_found', 404)
            with guard(entry['lease']):
                return entry['html']
