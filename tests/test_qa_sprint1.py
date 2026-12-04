"""Sprint 1 QA regressions. All data are synthetic; no real mailbox is used."""

import pytest

from backend.app import create_app
from backend.conversations import project
from backend.normalize import normalize
from backend.models import ProviderError
from backend.storage import Store
from test_backend import OWN, FakeProvider, FakeSecrets, TestClient, message, snap


def parse(raw):
    return normalize(raw, OWN, "INBOX", "10", "1", [], "inbox")


def attached_mail(content_type, filename, payload):
    return (
        f"From: alice@example.test\r\nTo: {OWN}\r\n"
        "Content-Type: multipart/mixed; boundary=outer\r\n\r\n"
        "--outer\r\nContent-Type: text/plain\r\n\r\nOuter body\r\n"
        f"--outer\r\nContent-Type: {content_type}\r\n"
        f'Content-Disposition: attachment; filename="{filename}"\r\n\r\n'
        f"{payload}\r\n--outer--\r\n"
    ).encode()


@pytest.mark.parametrize(
    "content_type,filename,payload",
    [
        ("message/rfc822", "forward.eml", "From: bob@example.test\r\nSubject: Nested\r\n\r\nAttached body"),
        (
            "multipart/mixed; boundary=inner",
            "bundle.mime",
            "--inner\r\nContent-Type: text/plain\r\n\r\nAttached body\r\n--inner--",
        ),
    ],
)
def test_attached_mime_container_is_not_parent_body(content_type, filename, payload):
    parsed = parse(attached_mail(content_type, filename, payload))
    assert parsed.body.strip() == "Outer body"
    assert len(parsed.attachments) == 1
    assert parsed.attachments[0]["filename"] == filename
    assert parsed.attachments[0]["size"] > 0


def test_successful_sync_updates_freshness_and_error_resets_it(tmp_path):
    FakeProvider.fail = False
    FakeProvider.snapshots = [snap([message()]), snap([], "sent")]
    app = create_app(
        store=Store(tmp_path / "qa.db"),
        provider_factory=FakeProvider,
        secret_store=FakeSecrets(),
        token="synthetic-qa-token",
    )
    client = TestClient(app, "http://127.0.0.1:8765", {"Authorization": "Bearer synthetic-qa-token"})
    account = client.post("/api/accounts", json={"email": OWN, "password": "synthetic-only"}).json()["id"]
    assert client.get("/api/accounts").json()["accounts"][0]["freshness"] == "stale"
    synced = client.post(f"/api/accounts/{account}/sync", json={})
    assert synced.status_code == 200
    assert synced.json()["freshness"] == "current"
    FakeProvider.fail = True
    try:
        assert client.post(f"/api/accounts/{account}/sync", json={}).status_code == 502
        assert client.get("/api/accounts").json()["accounts"][0]["freshness"] == "stale"
    finally:
        FakeProvider.fail = False


def test_cp1251_and_unknown_charset_do_not_crash():
    prefix = f"From: alice@example.test\r\nTo: {OWN}\r\n".encode()
    parsed = parse(
        prefix + b"Content-Type: text/plain; charset=windows-1251\r\n\r\n" + "Привет".encode("cp1251")
    )
    assert parsed.body == "Привет"
    parsed = parse(prefix + b"Content-Type: text/plain; charset=x-nonexistent\r\n\r\nHello")
    assert parsed.body == "Hello"


def test_timezone_sort_uses_instant_not_header_text():
    early = message("1", sender="alice@example.test", date="Mon, 02 Nov 2026 12:00:00 +0300")
    late = message("2", sender="bob@example.test", date="Mon, 02 Nov 2026 10:00:00 +0000")
    chats, _ = project(OWN, [early.dump(), late.dump()])
    assert chats[0]["participants"] == ["bob@example.test"]


def test_missing_ids_do_not_merge_independent_threads():
    a, b = message("1", mid=""), message("2", mid="")
    chats, buckets = project(OWN, [a.dump(), b.dump()])
    assert len(chats) == 1
    assert len({m["thread_id"] for m in buckets[chats[0]["id"]]}) == 2


def test_quoted_names_domains_cc_and_outgoing_bcc_are_not_personal_groups():
    raw = (
        f'From: "Doe, Alice" <alice@EXAMPLE.TEST>\r\nTo: {OWN}\r\nCc: bob@example.test\r\n\r\nBody'
    ).encode()
    parsed = parse(raw)
    assert parsed.sender.name == "Doe, Alice"
    assert parsed.sender.email == "alice@example.test"
    chats, _ = project(OWN, [parsed.dump()])
    assert chats[0]["kind"] == "group"
    outgoing = normalize(
        (f"From: {OWN}\r\nTo: alice@example.test\r\nBcc: bob@example.test\r\n\r\nBody").encode(),
        OWN,
        "Sent",
        "1",
        "1",
        [],
        "sent",
    )
    chats, _ = project(OWN, [outgoing.dump()])
    assert chats[0]["kind"] == "group" and chats[0]["participated"]


def test_malformed_date_uses_internaldate_and_multiple_from_is_uncertain():
    raw = (
        f"From: alice@example.test, bob@example.test\r\nTo: {OWN}\r\n"
        "Date: invalid\r\nMessage-ID: broken\r\n\r\nBody"
    ).encode()
    parsed = normalize(raw, OWN, "INBOX", "1", "1", [], "inbox", "2026-11-02T10:00:00+00:00")
    assert parsed.date == "2026-11-02T10:00:00+00:00"
    assert parsed.direction == "unknown"
    chats, _ = project(OWN, [parsed.dump()])
    assert chats[0]["kind"] != "personal"


def test_missing_folder_snapshot_must_not_silently_purge_cache(tmp_path):
    store = Store(tmp_path / "risk.db")
    account = store.add_account(OWN)["id"]
    incoming = message()
    outgoing = message("2", sender=OWN, to="alice@example.org", role="sent")
    store.sync(account, [snap([incoming]), snap([outgoing], "sent")], 50)
    # Simulate incomplete discovery: absence from LIST is not authoritative deletion.
    with pytest.raises(ProviderError):
        store.sync(account, [snap([incoming])], 50)
    _, buckets = store.projections(account)
    assert sum(map(len, buckets.values())) == 2


def test_conflicting_message_ids_must_not_merge_unrelated_threads():
    a = message("1", mid="<collision@example.test>", subject="Independent A", body="Body A")
    b = message("2", mid="<collision@example.test>", subject="Independent B", body="Body B")
    chats, buckets = project(OWN, [a.dump(), b.dump()])
    assert len({m["thread_id"] for m in buckets[chats[0]["id"]]}) == 2


def test_inbox_sent_copies_currently_remain_separate_occurrences(tmp_path):
    """QA-005 observation, not an approved visual deduplication policy."""
    store = Store(tmp_path / "copies.db")
    account = store.add_account(OWN)["id"]
    incoming = message()
    copy_in_sent = message(folder="Sent", role="sent")
    store.sync(account, [snap([incoming]), snap([copy_in_sent], "sent")], 50)
    store.sync(account, [snap([incoming]), snap([copy_in_sent], "sent")], 50)
    chats, buckets = store.projections(account)
    values = buckets[chats[0]["id"]]
    assert len(values) == 2
    assert len({m["id"] for m in values}) == 2
    assert len({m["message_id"] for m in values}) == 1
    assert len({m["body"] for m in values}) == 1
