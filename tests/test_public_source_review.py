"""Synthetic byte strings only; never scan credentials or a user profile."""
from scripts.review.public_source import findings


def test_scanner_reports_locations_without_secret_values():
    token = b"ghp_" + b"X" * 36
    rows = findings(b"first\n" + token + b"\npassword='synthetic-private-value'", "fixture.py", "a" * 40)
    assert {row["rule"] for row in rows} == {"service_token", "credential_literal_review"}
    assert rows[0]["line"] == 2
    assert token.decode() not in str(rows)
    assert "synthetic-private-value" not in str(rows)


def test_reserved_emails_are_not_personal_contact_findings():
    rows = findings(b"a@example.test b@example.com c@personal.example.org /home/tester/project", "fixture", "b" * 40)
    assert [row["rule"] for row in rows] == ["local_path_review", "email_contact_review"]


def test_doc_checker_checks_images_but_ignores_network_and_fenced_examples(tmp_path):
    from scripts.review.check_docs import check

    (tmp_path / "actual.md").write_text("# Actual\n")
    doc = tmp_path / "README.md"
    doc.write_text("[Actual](actual.md)\n![Missing](missing.png)\n[Web](https://example.test/)\n```\n[Example](not-a-file)\n```\n")
    report = check([doc])
    assert report["checked_local_links"] == 2
    assert report["external_links_not_fetched"] == 1
    assert len(report["broken"]) == 1
    assert report["broken"][0]["target"] == "missing.png"


def test_history_review_finds_removed_synthetic_literal_while_current_tree_is_clean(tmp_path):
    import subprocess

    from scripts.review.public_source import review

    def git(*args):
        return subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=Synthetic Reviewer", "-c", "user.email=reviewer@example.test", *args], check=True, capture_output=True)

    git("init", "-q")
    source = tmp_path / "fixture.py"
    source.write_text("password='synthetic-history-only'\n")
    git("add", "fixture.py")
    git("commit", "-qm", "Synthetic first")
    source.write_text("value = 1\n")
    git("add", "fixture.py")
    git("commit", "-qm", "Synthetic clean tree")
    historical, current = review(tmp_path), review(tmp_path, history=False)
    assert historical["commits"] == 2
    assert any(row["rule"] == "credential_literal_review" for row in historical["findings"])
    assert current["findings"] == []
    assert "synthetic-history-only" not in str(historical)
