"""Read-only Git source/history review. Findings never contain matched secret values.

Heuristics require human review; this is neither credential validation nor a clean bill of health.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
from pathlib import Path
import re
import subprocess

MAX_BLOB = 20 * 1024 * 1024
RULES = {
    "private_key_material": re.compile(rb"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----\s+[A-Za-z0-9+/=\r\n]{64,}"),
    "service_token": re.compile(rb"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|AKIA[A-Z0-9]{16}|xox[baprs]-[A-Za-z0-9-]{20,})\b"),
    "credential_literal_review": re.compile(rb'''(?i)["']?(?:password|client_secret|vault_key|refresh_token|otp_seed|totp_secret)["']?\s*[:=]\s*["']([^"'\r\n]{8,})["']'''),
    "local_path_review": re.compile(rb"(?:/home/[^/\s]+/|/mnt/c/Users/[^/\s]+/|[A-Z]:[\\/]+Users[\\/]+[^\\/\s]+[\\/])"),
    "email_contact_review": re.compile(rb"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
}
RESERVED = re.compile(rb"(?:\.test|\.invalid|\.localhost|@example\.(?:com|org|net)|@localhost\.[a-z]+)$", re.I)


def git(root: Path, *args: str, data: bytes | None = None) -> bytes:
    return subprocess.run(["git", "-C", str(root), *args], input=data, capture_output=True, check=True).stdout


def findings(data: bytes, path: str, oid: str) -> list[dict]:
    result = []
    for rule, pattern in RULES.items():
        for match in pattern.finditer(data):
            value = match.group(0)
            if rule == "email_contact_review" and RESERVED.search(value):
                continue
            result.append({"rule": rule, "path": path, "blob": oid, "line": data[:match.start()].count(b"\n") + 1,
                           "fingerprint": hashlib.sha256(value).hexdigest()[:16],
                           "severity": "BLOCK" if rule in {"private_key_material", "service_token"} else "REVIEW"})
    return result


def review(root: Path, history: bool = True) -> dict:
    listing = git(root, "rev-list", "--objects", "--all") if history else git(root, "ls-tree", "-r", "HEAD")
    objects = {}
    for line in listing.decode("utf-8").splitlines():
        if history:
            oid, _, path = line.partition(" ")
        else:
            meta, path = line.split("\t", 1)
            oid = meta.split()[2]
        # A filename can itself contain a contact. Do not reproduce it in reports.
        safe_path = RULES["email_contact_review"].sub(b"[redacted-contact]", path.encode()).decode()
        objects[oid] = safe_path
    checks = git(root, "cat-file", "--batch-check", data=("\n".join(objects) + "\n").encode()).decode().splitlines()
    blobs, oversized = [], []
    for row in checks:
        oid, kind, size = row.split()
        if kind != "blob":
            continue
        if int(size) > MAX_BLOB:
            oversized.append({"blob": oid, "path": objects[oid], "size": int(size)})
        else:
            blobs.append(oid)
    results, binaries = [], []
    for start in range(0, len(blobs), 64):
        output = io.BytesIO(git(root, "cat-file", "--batch", data=("\n".join(blobs[start:start + 64]) + "\n").encode()))
        while header := output.readline():
            oid, _, size = header.decode().split()
            data = output.read(int(size))
            assert output.read(1) == b"\n"
            if b"\0" in data:
                binaries.append({"blob": oid, "path": objects[oid], "size": len(data)})
            results.extend(findings(data, objects[oid], oid))
    authors = set(git(root, "log", "--all", "--format=%an <%ae>").splitlines())
    return {"head": git(root, "rev-parse", "HEAD").decode().strip(), "history": history,
            "commits": int(git(root, "rev-list", "--all", "--count")), "blob_count": len(blobs),
            "author_identity_count": len(authors), "author_contact_consent_required": bool(authors),
            "oversized_unscanned": oversized, "binary_inventory": binaries, "findings": results,
            "status": "REQUIRES_HUMAN_REVIEW", "note": "No matched values are emitted. Review fixtures, licenses, metadata and binaries before publication."}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--current", action="store_true", help="HEAD blobs only, not untracked/working-tree changes")
    parser.add_argument("--output", type=Path, required=True, help="Private external report; do not commit raw review inventories")
    args = parser.parse_args()
    report = review(args.repo, not args.current)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    args.output.chmod(0o600)
    counts = {rule: sum(row["rule"] == rule for row in report["findings"]) for rule in RULES}
    print(json.dumps({"status": report["status"], "blobs": report["blob_count"], "commits": report["commits"],
                      "rules": counts, "binary_versions": len(report["binary_inventory"]),
                      "oversized_unscanned": len(report["oversized_unscanned"])}))


if __name__ == "__main__":
    main()
