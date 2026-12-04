"""Synthetic image relay protocol only. No provider, DNS, vault or real URLs."""
import io
import http.client
import socket
import ssl
from types import SimpleNamespace
import pytest
from backend.image_proxy import ImageProxy, ImageFailure, fetch_https_image
from backend.mail_access.real_read import ImapEgress
from backend.mail_access.probe_budget import ProbeBudget
from backend.mail_html import sanitize, https_image_url
from backend.auth.oidc import AuthFailure
from test_mail_reading import PNG


@pytest.mark.parametrize('url', ['http://images.example.test/x', 'https://u:p@images.example.test/x', 'https://images.example.test:444/x', 'https://images.example.test/x#fragment', 'file:///x', 'data:image/png;base64,eA==', 'https://images.example.test/x\r\nCookie:x', 'https://images.example.test\\@127.0.0.1/x'])
def test_image_url_grammar_rejects_non_https_or_ambiguous_destinations(url):
    assert https_image_url(url) is None


@pytest.mark.parametrize('address', ['127.0.0.1', '10.0.0.1', '169.254.169.254', '::1', '::ffff:127.0.0.1', '64:ff9b::7f00:1'])
def test_image_pin_rejects_private_dns_and_mixed_rebinding_sets_before_connect(address):
    egress = ImapEgress(resolver=lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', ('93.184.216.34', 443)), (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', (address, 443))], socket_factory=lambda *a: pytest.fail('must not connect'))
    egress.endpoints = frozenset({('images.example.test', 443)})
    with ProbeBudget(1), pytest.raises(AuthFailure):
        egress.socket('images.example.test', 443, ssl.create_default_context(), lambda: None)


@pytest.mark.parametrize('status,headers,body,ok', [
    (200, b'Content-Type: image/png\r\n', PNG, True),
    (302, b'Location: https://127.0.0.1/private\r\n', b'', False),
    (200, b'Content-Type: image/svg+xml\r\n', b'<svg/>', False),
    (200, b'Content-Type: image/png\r\nContent-Encoding: gzip\r\n', PNG, False),
    (200, b'Content-Type: image/png\r\nContent-Length: 999999\r\n', b'', False),
    (200, b'Content-Type: image/png\r\n', b'x' * 262145, False),
    (200, b'X-Large: ' + b'x' * 9000 + b'\r\nContent-Type: image/png\r\n', b'', False),
])
def test_image_http_is_bounded_pinned_and_never_redirects_or_forwards_credentials(monkeypatch, status, headers, body, ok):
    sent, calls = [], []
    class Wire:
        closed = False
        def sendall(self, value):
            sent.append(value)
        def makefile(self, *a, **k):
            return io.BytesIO(b'HTTP/1.1 ' + str(status).encode() + b' Status\r\nConnection: close\r\n' + headers + b'\r\n' + body)
        def close(self):
            self.closed = True
    wire = Wire()
    def pinned(self, host, port, context, checkpoint):
        calls.append((host, port))
        assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
        checkpoint()
        return wire
    monkeypatch.setattr(ImapEgress, 'socket', pinned)
    if ok:
        assert fetch_https_image('https://images.example.test/pixel?synthetic=1', lambda: None) == (PNG, 'image/png')
    else:
        with pytest.raises((ImageFailure, http.client.HTTPException)):
            fetch_https_image('https://images.example.test/pixel?synthetic=1', lambda: None)
    request = b''.join(sent).lower()
    assert b'cookie:' not in request and b'authorization:' not in request and b'referer:' not in request
    assert calls == [('images.example.test', 443)] and wire.closed


def test_relay_requires_independent_deployment_and_views_are_session_scoped_and_expiring():
    with pytest.raises(ValueError):
        ImageProxy()
    images = {}
    html = sanitize('<p>Before</p><img width="120" src="https://images.example.test/logo"><p>After</p>', {}, remote_resources=images)
    proxy = ImageProxy(separate_network_confirmed=True, fetcher=lambda *a: (PNG, 'image/png'))
    lease = SimpleNamespace(user_id='alice',session_id='a',account_id='account-a')
    result = proxy.render(lease, 'message-a', {'html_body':html,'remote_images':images}, lambda: None)
    from contextlib import nullcontext
    def guard(lease):
        return nullcontext()
    actual = proxy.lookup(result['view'], lease, 'account-a','message-a',guard)
    assert 'data:image/png;base64,' in actual and 'width="120"' in actual
    assert actual.index('Before') < actual.index('<img') < actual.index('After')
    other = SimpleNamespace(user_id='bob',session_id='b',account_id='account-a')
    with pytest.raises(AuthFailure):
        proxy.lookup(result['view'],other,'account-a','message-a',guard)
    proxy.views[result['view']]['expires'] = 0
    with pytest.raises(AuthFailure):
        proxy.lookup(result['view'],lease,'account-a','message-a',guard)


def test_image_view_cannot_survive_session_change_or_revoke_and_rate_limit_is_explicit():
    from contextlib import nullcontext
    resources = {}
    html = sanitize('<img src="https://images.example.test/logo">', {}, remote_resources=resources)
    proxy = ImageProxy(separate_network_confirmed=True, fetcher=lambda *args: (PNG, 'image/png'))
    owner = SimpleNamespace(user_id='alice',session_id='a',account_id='account-a')
    def guard(lease):
        return nullcontext()
    result = proxy.render(owner,'mail',{'html_body':html,'remote_images':resources},lambda: None)
    fresh = SimpleNamespace(user_id='alice',session_id='new',account_id='account-a')
    with pytest.raises(AuthFailure):
        proxy.lookup(result['view'],fresh,'account-a','mail',guard)
    def revoked(lease):
        raise AuthFailure('permission_revoked',403)
    with pytest.raises(AuthFailure):
        proxy.lookup(result['view'],owner,'account-a','mail',revoked)
    for _ in range(4):
        proxy.render(owner,'mail',{'html_body':html,'remote_images':resources},lambda: None)
    with pytest.raises(AuthFailure) as error:
        proxy.render(owner,'mail',{'html_body':html,'remote_images':resources},lambda: None)
    assert error.value.code == 'image_request_limited'
    assert len(proxy.views) <= 4


def test_image_tls_failure_never_falls_back_or_retries(monkeypatch):
    attempts = []
    def fail(self, host, port, context, checkpoint):
        attempts.append((host, port))
        assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
        raise ssl.SSLCertVerificationError('synthetic certificate failure')
    monkeypatch.setattr(ImapEgress, 'socket', fail)
    with pytest.raises(ssl.SSLCertVerificationError):
        fetch_https_image('https://images.example.test/image', lambda: None)
    assert attempts == [('images.example.test', 443)]


def test_background_images_are_materialized_in_place_only_after_consent():
    from contextlib import nullcontext
    resources = {}
    source = '<table><tr><td background="https://images.example.test/banner" style="height:120px;background-color:#ffffff;background-size:cover;background-position:center">Content</td></tr></table>'
    safe = sanitize(source, {}, remote_resources=resources)
    assert 'https://' not in safe and 'background-image:' not in safe
    assert 'data-remote-background="r0"' in safe and resources['r0']['kind'] == 'background'
    owner = SimpleNamespace(user_id='alice',session_id='a',account_id='account-a')
    proxy = ImageProxy(separate_network_confirmed=True, fetcher=lambda *args: (PNG, 'image/png'))
    result = proxy.render(owner,'mail',{'html_body':safe,'remote_images':resources},lambda: None)
    def guard(lease):
        return nullcontext()
    document = proxy.lookup(result['view'],owner,'account-a','mail',guard)
    assert 'background-image:url(data:image/png;base64,' in document
    assert 'height:120px' in document and '>Content</td>' in document
    proxy.close()
    assert not proxy.views
