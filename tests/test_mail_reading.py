"""Synthetic MIME projections; no provider/network or user stores."""
import base64
from email.message import EmailMessage
from backend.normalize import normalize
from backend.mail_html import sanitize, raster_uri, MAX_HTML

PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aWQ0AAAAASUVORK5CYII=')


def parsed(mail):
    return normalize(mail.as_bytes(), 'owner@example.test', 'INBOX', '1', '1', [], 'inbox')


def test_plain_source_semantics_unchanged():
    m = EmailMessage()
    text = 'Кириллица  пробелы\n\n> цитата\n  отступ\n&amp; <literal>\n' + 'x' * 4000
    m.set_content(text)
    result = parsed(m)
    assert result.body == text + '\n'
    assert result.html_body is None


def test_html_cid_and_plain_alternative_are_message_local():
    m = EmailMessage()
    m.set_content('Original plain\n\n> quote')
    m.add_alternative('<p>Hello</p><img src="cid:logo"><img src="cid:foreign"><img src="https://tracker.example.test/p">', subtype='html')
    m.get_payload()[1].add_related(PNG, maintype='image', subtype='png', cid='<logo>')
    a = parsed(m)
    assert a.body == 'Original plain\n\n> quote\n'
    assert 'data:image/png;base64,' in a.html_body
    assert 'https://tracker' not in a.html_body
    other = EmailMessage()
    other.set_content('<img src="cid:logo">', subtype='html')
    assert 'data:' not in parsed(other).html_body


def test_xss_and_resource_allowlist():
    source = '''<script>alert(1)</script><style>@import 'https://evil'</style><form><input></form>
    <svg><script>alert(2)</script></svg><iframe src="https://evil"></iframe>
    <p onclick="evil()" style="background:url(https://evil)">Safe &amp; text</p>
    <a href="javascript:alert(1)">bad</a><a href="https://example.test/a">good</a>
    <img src="file:///etc/passwd"><img src="data:image/svg+xml,bad"><table><tr><td>Cell</td></tr></table>'''
    safe = sanitize(source, {})
    for value in ('script', 'onclick', 'style=', 'javascript:', 'file:', 'svg', 'iframe', 'form', 'https://evil'):
        assert value not in safe
    assert 'Safe &amp; text' in safe and '<table>' in safe
    assert 'rel="noopener noreferrer"' in safe
    assert sanitize('x' * (MAX_HTML + 1), {}) is None


def test_cid_rejects_svg_wrong_type_and_oversize():
    assert raster_uri(PNG, 'image/png')
    assert raster_uri(b'<svg/>', 'image/png') is None
    assert raster_uri(PNG, 'image/svg+xml') is None
    assert raster_uri(PNG + b'x' * 300000, 'image/png') is None


def test_html_only_display_strips_source_indentation_without_rewriting_body():
    m = EmailMessage()
    m.set_content('<div>\n    <p>Привет</p>\n    <p>Второй абзац</p><pre> x  y\n\n z</pre>\n</div>', subtype='html')
    result = parsed(m)
    assert '    ' in result.body
    assert '    ' not in result.display_body
    assert ' x  y\n\n z' in result.display_body


def test_exact_approved_css_hash_matches_frontend_document():
    import hashlib
    from pathlib import Path
    from backend.mail_html import HTML_STYLE_HASH

    source = (Path(__file__).resolve().parents[1] / 'frontend/src/helpers.ts').read_text()
    style = source.split('<style>')[1].split('</style>')[0]
    from backend.mail_html import DOCUMENT_STYLE
    assert DOCUMENT_STYLE == style
    assert HTML_STYLE_HASH == 'sha256-' + base64.b64encode(hashlib.sha256(style.encode()).digest()).decode()


def test_ambiguous_cid_never_chooses_an_attachment():
    m = EmailMessage()
    m.set_content('<img src="cid:same">', subtype='html')
    m.make_related()
    m.add_related(PNG, maintype='image', subtype='png', cid='<same>')
    m.add_related(PNG, maintype='image', subtype='png', cid='<same>')
    assert 'data:' not in parsed(m).html_body


def test_tracking_attributes_and_entity_url_bypasses_are_removed():
    source = '<meta http-equiv="refresh" content="0;url=https://tracker.example.test"><link rel="stylesheet" href="https://tracker.example.test/a"><video poster="https://tracker.example.test/a"></video><img srcset="https://tracker.example.test/a 2x" onerror="x()"><a href="java&#x0a;script:alert(1)">bad</a><p background="https://tracker.example.test" style="position:fixed">safe</p>'
    safe = sanitize(source, {})
    assert 'tracker.example.test' not in safe
    assert 'href=' not in safe
    assert 'style=' not in safe and 'onerror=' not in safe
    assert sanitize('&lt;img src=x onerror=alert(1)&gt;', {}) == '&lt;img src=x onerror=alert(1)&gt;'


def test_raster_dimensions_and_repeated_cid_output_are_bounded():
    import struct
    from backend.mail_html import MAX_IMAGES

    assert raster_uri(PNG[:16] + struct.pack('>II', 100000, 100000) + PNG[24:], 'image/png') is None
    uri = raster_uri(PNG + b'x' * 1000, 'image/png')
    safe = sanitize('<img src="cid:a">' * 10000, {'a': uri})
    assert safe is not None
    assert 'aria-label="Изображение заблокировано"' in safe
    assert len(safe) < MAX_IMAGES * 4
    assert safe.count(uri) * len(uri) <= MAX_IMAGES * 2


def test_newsletter_table_widths_are_bounded_and_never_admit_css_or_resource_urls():
    from pathlib import Path
    source = (Path(__file__).resolve().parents[1] / 'frontend/tests/fixtures/table-newsletter.html').read_text()
    safe = sanitize(source, {})
    import json
    expected = json.loads((Path(__file__).resolve().parents[1] / 'frontend/tests/fixtures/table-newsletter.safe.json').read_text())
    assert safe == expected['html']
    assert 'width="640"' in safe and 'width="200"' in safe and 'width="100%"' in safe
    assert 'tracker.example.test' not in safe and 'background-color:#edf1f5' in safe
    assert 'class="blocked-image"' in safe and 'height=' not in safe
    for width in ['99999', '5000', '-1', '101%', '0', 'url(https://tracker.example.test)', '10;position:fixed']:
        assert 'width=' not in sanitize(f'<table width="{width}"><tr><td>x</td></tr></table>', {})
    assert 'width="640"' in sanitize('<table style="width:640px;background:url(https://tracker.example.test)"><tr><td>x</td></tr></table>', {})
    assert 'style=' not in sanitize('<table style="width:expression(evil())"><tr><td>x</td></tr></table>', {})


def test_css_preserves_passive_presentation_and_rejects_resource_or_executable_grammar():
    from backend.mail_css import style
    safe = style('background-color:#ffffff;color:rgb(24,37,46);padding:12px 20px;margin:0 auto;border-collapse:collapse;border:1px solid #dddddd;font-family:"Arial", sans-serif;font-size:14px;max-width:640px;text-align:center;line-height:150%')
    for value in ['background-color:#ffffff', 'padding:12px 20px', 'border-collapse:collapse', 'font-size:14px', 'line-height:150%']:
        assert value in safe
    for source in ['background:url(https://tracker.example.test/x)', 'color:expression(alert(1))', 'font-family:url(x)', 'position:fixed;z-index:9999', r'background:u\72l(x)', 'width:9999px', 'width:calc(100% + 1px)', 'color:var(--x)', 'color:red/*x*/', 'padding:-10px', 'behavior:url(x)', '-moz-binding:url(x)']:
        assert style(source) == ''
    assert style('color:red!important') == 'color:red !important'
    safe_html = sanitize('<body bgcolor="#ffffff" style="color:#222222;padding:16px"><table border="0" cellpadding="12" cellspacing="0" style="border-collapse:collapse"><tr><td bgcolor="#eeeeee" align="center">Текст</td></tr></table></body>', {})
    assert 'background-color:#ffffff' in safe_html and 'padding:16px' in safe_html
    assert 'cellpadding="12"' in safe_html and 'align="center"' in safe_html


def test_image_resource_types_are_distinguished_and_never_auto_loaded():
    m = EmailMessage()
    m.set_content('Plain alternative')
    m.add_alternative('<img src="cid:good" width="40"><img src="cid:missing"><img src="https://images.example.test/banner" width="600"><img src="cid:svg"><img src="cid:large">', subtype='html')
    part = m.get_payload()[1]
    part.add_related(PNG, maintype='image', subtype='png', cid='<good>')
    part.add_related(b'<svg/>', maintype='image', subtype='svg+xml', cid='<svg>')
    part.add_related(PNG+b'x'*262144, maintype='image', subtype='png', cid='<large>')
    message = parsed(m)
    assert message.image_status == {'embedded':1,'cid_missing':1,'remote':1,'unsupported_type':1,'resource_limit':1}
    assert list(message.remote_images) == ['r0']
    assert message.remote_images['r0']['url'] == 'https://images.example.test/banner'
    assert 'https://' not in message.html_body and 'data:image/png' in message.html_body
    resources = {}
    safe = sanitize('<img src="https://images.example.test/x">'*30, {}, remote_resources=resources)
    assert len(resources) == 8 and safe.count('data-remote-image=') == 8


def test_cid_declared_dimensions_preserve_aspect_ratio():
    safe = sanitize('<img src="cid:a" width="600" height="300">', {'a':raster_uri(PNG,'image/png')})
    assert 'aspect-ratio:600/300' in safe and 'width="600"' in safe and 'height="300"' in safe


def test_percent_encoded_cid_is_local_only_and_cannot_be_a_path_or_url():
    uri = raster_uri(PNG, 'image/png')
    assert uri in sanitize('<img src="cid:logo%40example.test">', {'logo@example.test':uri})
    for reference in ['cid:%2fetc%2fpasswd', 'cid:https%3a%2f%2fimages.example.test', 'cid:%0alogo%40example.test', 'cid:logo%2540example.test']:
        assert 'src=' not in sanitize(f'<img src="{reference}">', {'logo@example.test':uri})


def test_fixed_measurement_source_hash_and_browser_fixture_are_locked():
    import hashlib
    import json
    from pathlib import Path
    from backend.mail_measurement import MEASURER, MEASURER_HASH
    from backend.mail_html import DOCUMENT_POLICY, document

    root = Path(__file__).resolve().parents[1]
    helpers = (root / 'frontend/src/helpers.ts').read_text()
    assert helpers.split('export const MAIL_MEASURER = `', 1)[1].split('`;', 1)[0] == MEASURER
    assert MEASURER_HASH in helpers
    assert MEASURER_HASH == 'sha256-' + base64.b64encode(hashlib.sha256(MEASURER.encode()).digest()).decode()
    assert "script-src '" + MEASURER_HASH + "'" in DOCUMENT_POLICY
    assert 'sandbox allow-scripts;' in DOCUMENT_POLICY
    assert 'unsafe-eval' not in DOCUMENT_POLICY and "script-src-attr 'none'" in DOCUMENT_POLICY
    assert 'allow-same-origin' not in DOCUMENT_POLICY and 'allow-popups' not in DOCUMENT_POLICY
    for forbidden in ('eval(', 'Function(', 'fetch(', 'XMLHttpRequest', 'cookie', 'localStorage', '__TAURI__'):
        assert forbidden not in MEASURER
    fixture = json.loads((root / 'frontend/tests/fixtures/html-measurement.json').read_text())
    assert fixture['policy'] == DOCUMENT_POLICY
    assert fixture['document'] == document('<p>MEASURED_CONTENT</p>', 'light', fixture['measurement'])
    assert "script-src 'self'" in fixture['desktop_policy']
    assert 'unsafe-eval' not in fixture['desktop_policy']


def test_display_complexity_caps_do_not_rewrite_stored_mime_or_enable_sender_scripts():
    from backend.mail_html import display_allowed, document, DISPLAY_NOTICE
    identifier = '00000000-0000-4000-8000-000000000001'
    assert display_allowed('<p>x</p>' * 4096)
    assert display_allowed('<div>' * 64 + 'x' + '</div>' * 64)
    for content in ('<p>x</p>' * 4097, '<div>' * 65 + 'x' + '</div>' * 65, 'x' * (3 * 1024 * 1024 + 1), '<script src="https://tracker.example.test/x"></script>'):
        assert not display_allowed(content)
        result = document(content, 'light', identifier)
        assert DISPLAY_NOTICE in result and content not in result
    assert '<script>' not in document('<p>x</p>', measurement='"><script>bad()</script>')


def test_jury_newsletter_is_reproducible_synthetic_mime_with_local_cid():
    import json
    from pathlib import Path
    from scripts.preview.generate_fixtures import projection

    fixture = json.loads((Path(__file__).resolve().parents[1] / 'frontend/tests/fixtures/jury-newsletter.safe.json').read_text())
    assert projection() == fixture
    assert fixture['image_status'] == {'embedded': 1}
    assert 'data:image/png;base64,' in fixture['html']
    assert 'https://' not in fixture['html'] and '<script' not in fixture['html']
