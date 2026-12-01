"""Symmetric encryption for the few things Lethe must keep secret at rest.

* the subject id of a queued or in-progress deletion job (needed to search
  stores for untracked copies), erased as soon as the job finishes
* tenant secrets (store API keys) in hosted mode
"""

from __future__ import annotations

import os
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken


class DecryptError(Exception):
    pass


class SecretBox:
    def __init__(self, key: bytes):
        self._fernet = Fernet(key)

    @classmethod
    def generate(cls) -> "SecretBox":
        return cls(Fernet.generate_key())

    @classmethod
    def load_or_create(cls, path: str) -> "SecretBox":
        env = os.environ.get("LETHE_MASTER_KEY")
        if env:
            return cls(env.encode())
        p = Path(path)
        if p.exists():
            return cls(p.read_bytes().strip())
        key = Fernet.generate_key()
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(key)
        return cls(key)

    def encrypt(self, value: str) -> str:
        return self._fernet.encrypt(value.encode()).decode()

    def decrypt(self, token: str) -> str:
        try:
            return self._fernet.decrypt(token.encode()).decode()
        except InvalidToken as exc:
            raise DecryptError("could not decrypt: wrong master key or corrupted value") from exc
