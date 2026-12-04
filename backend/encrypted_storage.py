"""Opt-in DB-API boundary. Not selected by any production launcher; no plaintext fallback."""

import sqlite3


class EncryptedStorageError(RuntimeError):
    pass


class Cursor:
    def __init__(self, connection, native):
        self.connection, self.native = connection, native

    def __getattr__(self, name):
        value = getattr(self.native, name)
        if callable(value):
            return lambda *a, **kw: self.connection.invoke(value, *a, **kw)
        return value

    def __iter__(self):
        return self

    def __next__(self):
        return self.connection.invoke(next, self.native)


class Connection:
    def __init__(self, path, key):
        if not isinstance(key, bytes) or len(key) != 32:
            raise EncryptedStorageError("encryption_key_unavailable")
        from sqlcipher3 import dbapi2 as driver

        self.driver = driver
        self.native = None
        try:
            self.native = driver.connect(path, check_same_thread=False)
            self.native.execute("PRAGMA key=\"x'" + key.hex() + "'\"")
            if not self.native.execute("PRAGMA cipher_version").fetchone():
                raise EncryptedStorageError("cipher_unavailable")
            self.native.execute("SELECT count(*) FROM sqlite_master").fetchone()
            self.native.execute("PRAGMA temp_store=MEMORY")
            self.native.row_factory = driver.Row
        except Exception:
            if self.native is not None:
                self.native.close()
            raise EncryptedStorageError("encrypted_storage_unavailable") from None

    def invoke(self, function, *args, **kwargs):
        try:
            return function(*args, **kwargs)
        except self.driver.Error as error:
            # Preserve API error classes, never expose raw SQL/data/crypto diagnostics.
            kind = getattr(sqlite3, type(error).__name__, sqlite3.DatabaseError)
            if not isinstance(kind, type) or not issubclass(kind, sqlite3.Error):
                kind = sqlite3.DatabaseError
            raise kind("encrypted_storage_operation_failed") from None

    @property
    def row_factory(self):
        return sqlite3.Row

    @row_factory.setter
    def row_factory(self, value):
        if value is not sqlite3.Row:
            raise EncryptedStorageError("unsupported_row_factory")
        self.native.row_factory = self.driver.Row

    def cursor(self):
        return Cursor(self, self.invoke(self.native.cursor))

    def execute(self, *a, **kw):
        return Cursor(self, self.invoke(self.native.execute, *a, **kw))

    def executemany(self, *a, **kw):
        return Cursor(self, self.invoke(self.native.executemany, *a, **kw))

    def executescript(self, *a, **kw):
        return Cursor(self, self.invoke(self.native.executescript, *a, **kw))

    def __getattr__(self, name):
        value = getattr(self.native, name)
        if callable(value):
            return lambda *a, **kw: self.invoke(value, *a, **kw)
        return value

    def __enter__(self):
        self.invoke(self.native.__enter__)
        return self

    def __exit__(self, *args):
        return self.invoke(self.native.__exit__, *args)
