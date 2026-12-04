# Agent rules

Read README.md, ARCHITECTURE.md, SECURITY.md, DEVELOPMENT.md and the current scoped task before changes. Explicit scoped implementation requests authorize bounded code/tests/docs work; unapproved ideas remain proposals.

Preserve shared Mail Core/UI with separate Web/Desktop adapters. No fake functions or guarantees. Do not rewrite stable components for cosmetics or alter production dependency/crypto policy by assumption.

Use synthetic providers, isolated databases and disposable browser/IdP profiles. Do not read real mail, send real messages, touch user vaults/databases/Keycloak profiles or migrate data without explicit authorization. A temporary data directory does not isolate OS vault discovery: use fail-keyring/synthetic Desktop tests, never spoof CI/disposable guards.

Preserve TLS/MFA, owner/workspace/device/session fences, purpose grants/epochs, draft CAS/recovery, immutable source/MIME, original send UUID and Outbox/Sent uncertainty. No blind SMTP/APPEND retry or protected evidence deletion.

Never print or commit secrets, mail, SQLite, private logs/backups, raw AI sessions or design inputs. Scan reports contain locations/fingerprints only and remain outside Git. Retain required third-party attribution; do not select an OSS license for the owner.

Run relevant frontend/backend/DOM/typecheck/build/lint/diff gates. Missing tooling means BLOCKED, not PASS; synthetic DOM is not Windows installer/live provider acceptance. Inspect exact staged paths/diff before commit. No broad staging of unreviewed files.

Main agent owns synthesis; no agent delegation without explicit authorization. Push/publication, visibility changes, destructive actions and real account operations require relevant user permission. No force-push/history/tag rewrite, binary Release or public deployment without separate authorization. Report changes, executed tests and remaining limitations.
