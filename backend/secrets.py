"""Secrets never enter SQLite. Fail closed on unknown/plaintext keyring backends."""

import threading


class SecretStore:
    def __init__(self):
        self._memory = {}
        self._lock = threading.Lock()
        self._backend = None
        try:
            import keyring

            backend = keyring.get_keyring()
            module = type(backend).__module__
            if module.startswith(
                ("keyring.backends.SecretService", "keyring.backends.macOS", "keyring.backends.Windows")
            ):
                self._backend = backend
        except Exception:
            pass

    @property
    def kind(self):
        return "keyring" if self._backend else "memory"

    def put(self, account_id: str, password: str, remember: bool = False):
        with self._lock:
            self._memory[account_id] = password
        if remember and self._backend:
            try:
                self._backend.set_password("email-messenger", account_id, password)
                return True
            except Exception:
                return False
        return False

    def get(self, account_id: str):
        with self._lock:
            value = self._memory.get(account_id)
        if value:
            return value
        if self._backend:
            try:
                return self._backend.get_password("email-messenger", account_id)
            except Exception:
                pass
        return None
