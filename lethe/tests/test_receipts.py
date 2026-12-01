from __future__ import annotations

import copy

from lethe.receipts import Signer, receipt_hash, verify_chain, verify_receipt


def test_sign_and_verify(signer):
    r = signer.sign({"receipt_id": "r1", "status": "completed", "summary": {"records_deleted": 3}})
    assert verify_receipt(r, signer.public_key) == (True, "valid")
    assert verify_receipt(r, signer.public_key_pem)[0]


def test_any_edit_breaks_the_signature(signer):
    r = signer.sign({"receipt_id": "r1", "summary": {"records_deleted": 3}})
    edited = copy.deepcopy(r)
    edited["summary"]["records_deleted"] = 30
    ok, reason = verify_receipt(edited, signer.public_key)
    assert not ok and "altered" in reason


def test_other_key_rejected(signer):
    r = signer.sign({"receipt_id": "r1"})
    ok, reason = verify_receipt(r, Signer.generate().public_key)
    assert not ok and "different key" in reason


def test_unsigned_rejected(signer):
    assert verify_receipt({"receipt_id": "r1"}, signer.public_key)[0] is False


def test_key_persists(tmp_path):
    path = str(tmp_path / "key.pem")
    a = Signer.load_or_create(path)
    b = Signer.load_or_create(path)
    assert a.key_id == b.key_id
    assert (tmp_path / "key.pem").stat().st_mode & 0o777 == 0o600


def test_chain(signer):
    r1 = signer.sign({"receipt_id": "r1", "previous_receipt_hash": None})
    r2 = signer.sign({"receipt_id": "r2", "previous_receipt_hash": receipt_hash(r1)})
    r3 = signer.sign({"receipt_id": "r3", "previous_receipt_hash": receipt_hash(r2)})
    assert verify_chain([r1, r2, r3], signer.public_key)[0]
    ok, reason = verify_chain([r1, r3], signer.public_key)  # r2 dropped
    assert not ok and "chain broken" in reason
