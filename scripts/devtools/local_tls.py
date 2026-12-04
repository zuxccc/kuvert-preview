"""Explicit local TLS leaf issuance; retain the existing CA and all private keys."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import os
import tempfile
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


def issue_leaf(config, root, private):
    ca_path = Path(config["oidc"]["identity_ca_file"])
    key_path = Path(config["tls_key"])
    root = root.resolve()
    if not all(path.resolve().is_relative_to(root) for path in [ca_path, key_path]):
        raise RuntimeError("TLS files must remain in the private development root")
    ca = x509.load_pem_x509_certificate(ca_path.read_bytes())
    if not ca.extensions.get_extension_for_class(x509.BasicConstraints).value.ca:
        raise RuntimeError("Existing local CA missing; no automatic replacement")
    target = root / "tls/localhost.pem"
    now = datetime.now(timezone.utc)
    if target.exists():
        leaf = x509.load_pem_x509_certificate(target.read_bytes())
        if (
            leaf.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
            or leaf.issuer != ca.subject
            or leaf.not_valid_after_utc <= now
            or leaf.public_key().public_numbers() != ca.public_key().public_numbers()
        ):
            raise RuntimeError("Existing TLS leaf differs or expired; refusing overwrite")
        leaf.verify_directly_issued_by(ca)
    else:
        key = serialization.load_pem_private_key(key_path.read_bytes(), None)
        if key.public_key().public_numbers() != ca.public_key().public_numbers():
            raise RuntimeError("Existing TLS key does not match local CA")
        if ca.not_valid_after_utc <= now + timedelta(hours=1):
            raise RuntimeError("Local CA expiry requires a separate operator renewal")
        leaf = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")]))
            .issuer_name(ca.subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(min(ca.not_valid_after_utc, now + timedelta(days=365)))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), True)
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), False)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False)
            .sign(key, hashes.SHA256())
        )
        private(target, leaf.public_bytes(serialization.Encoding.PEM))
    updated = {**config, "tls_cert": str(target)}
    if updated != config:
        with tempfile.NamedTemporaryFile(mode="w", dir=root, prefix=".tls-config-", delete=False) as output:
            temporary = Path(output.name)
            os.fchmod(output.fileno(), 0o600)
            json.dump(updated, output)
            output.flush()
            os.fsync(output.fileno())
        try:
            os.replace(temporary, root / "config.json")
        finally:
            temporary.unlink(missing_ok=True)
    print("TLS leaf configured; existing CA, private keys, issuer and user data preserved.")
