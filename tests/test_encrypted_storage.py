"""Optional SQLCipher contract. Run explicitly in the isolated Windows spike venv."""
import secrets
import sqlite3

import pytest

pytest.importorskip('sqlcipher3')
from backend.encrypted_storage import Connection, EncryptedStorageError


def test_encrypted_restart_fail_closed_and_no_plaintext(tmp_path):
    path, key = tmp_path / 'synthetic.db', secrets.token_bytes(32)
    db = Connection(path, key)
    db.execute('CREATE TABLE evidence (id TEXT PRIMARY KEY, body BLOB)')
    with db:
        db.execute('INSERT INTO evidence VALUES (?,?)', ('stable-uuid', b'synthetic-secret-canary'))
    db.close()
    db = Connection(path, key)
    assert dict(db.execute('SELECT * FROM evidence').fetchone()) == {
        'id': 'stable-uuid', 'body': b'synthetic-secret-canary'}
    db.close()
    for invalid in (None, b'', secrets.token_bytes(32)):
        with pytest.raises(EncryptedStorageError):
            Connection(path, invalid)
    assert b'synthetic-secret-canary' not in path.read_bytes()
    reader = sqlite3.connect(path)
    try:
        with pytest.raises(sqlite3.DatabaseError):
            reader.execute('SELECT * FROM evidence')
    finally:
        reader.close()


def test_integrity_error_rolls_back_and_streams_rows(tmp_path):
    db = Connection(tmp_path / 'transaction.db', secrets.token_bytes(32))
    try:
        db.execute('CREATE TABLE test (id INTEGER PRIMARY KEY)')
        with pytest.raises(sqlite3.IntegrityError, match='encrypted_storage_operation_failed'):
            with db:
                db.execute('INSERT INTO test VALUES (1)')
                db.execute('INSERT INTO test VALUES (1)')
        assert db.execute('SELECT count(*) FROM test').fetchone()[0] == 0
        with db:
            db.executemany('INSERT INTO test VALUES (?)', [(1,), (2,)])
        assert [row['id'] for row in db.execute('SELECT id FROM test ORDER BY id')] == [1, 2]
        with pytest.raises(sqlite3.OperationalError):
            db.execute('SELECT * FROM missing')
    finally:
        db.close()
