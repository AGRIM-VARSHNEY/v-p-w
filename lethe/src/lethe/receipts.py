"""Signed deletion receipts.

Each receipt is signed with Ed25519, so anyone holding the public key can check
it offline, without trusting or contacting the startup. Receipts are also
chained: each one carries the hash of the previous receipt for the same tenant,
so history can't be quietly rewritten or a receipt dropped without the chain
breaking.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

ALG = "Ed25519"


def canonical(obj: dict) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def receipt_hash(receipt: dict) -> str:
    return "sha256:" + hashlib.sha256(canonical(receipt)).hexdigest()


def _key_id(public_key: Ed25519PublicKey) -> str:
    raw = public_key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return hashlib.sha256(raw).hexdigest()[:16]


def public_key_pem(public_key: Ed25519PublicKey) -> str:
    return public_key.public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    ).decode()


class Signer:
    def __init__(self, private_key: Ed25519PrivateKey):
        self._key = private_key
        self.public_key = private_key.public_key()
        self.key_id = _key_id(self.public_key)

    @classmethod
    def generate(cls) -> "Signer":
        return cls(Ed25519PrivateKey.generate())

    @classmethod
    def load_or_create(cls, path: str) -> "Signer":
        p = Path(path)
        if p.exists():
            key = serialization.load_pem_private_key(p.read_bytes(), password=None)
            if not isinstance(key, Ed25519PrivateKey):
                raise ValueError(f"{path} is not an Ed25519 private key")
            return cls(key)
        signer = cls.generate()
        signer.save(path)
        return signer

    def save(self, path: str) -> None:
        pem = self._key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(pem)

    @property
    def public_key_pem(self) -> str:
        return public_key_pem(self.public_key)

    def sign(self, payload: dict) -> dict:
        body = {k: v for k, v in payload.items() if k != "signature"}
        sig = self._key.sign(canonical(body))
        return {
            **body,
            "signature": {"alg": ALG, "key_id": self.key_id, "value": base64.b64encode(sig).decode()},
        }


def verify_receipt(receipt: dict, public_key: Ed25519PublicKey | str) -> tuple[bool, str]:
    """Check a receipt's signature. Returns (ok, reason)."""
    if isinstance(public_key, str):
        loaded = serialization.load_pem_public_key(public_key.encode())
        if not isinstance(loaded, Ed25519PublicKey):
            return False, "public key is not Ed25519"
        public_key = loaded
    sig = receipt.get("signature")
    if not isinstance(sig, dict) or sig.get("alg") != ALG:
        return False, "missing or unsupported signature"
    if sig.get("key_id") != _key_id(public_key):
        return False, "receipt was signed with a different key"
    try:
        raw = base64.b64decode(sig.get("value", ""), validate=True)
    except ValueError:
        return False, "signature is not valid base64"
    body = {k: v for k, v in receipt.items() if k != "signature"}
    try:
        public_key.verify(raw, canonical(body))
    except InvalidSignature:
        return False, "signature does not match: the receipt was altered or forged"
    return True, "valid"


def verify_chain(receipts: list[dict], public_key: Ed25519PublicKey | str) -> tuple[bool, str]:
    """Check every receipt's signature and that each links to the one before it."""
    prev_hash = None
    for i, r in enumerate(receipts):
        ok, reason = verify_receipt(r, public_key)
        if not ok:
            return False, f"receipt {i} ({r.get('receipt_id')}): {reason}"
        if r.get("previous_receipt_hash") != prev_hash:
            return False, f"receipt {i} ({r.get('receipt_id')}): chain broken (a receipt is missing or was changed)"
        prev_hash = receipt_hash(r)
    return True, f"{len(receipts)} receipts, chain intact"
