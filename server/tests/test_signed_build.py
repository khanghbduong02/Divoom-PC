"""The signed build's acceptance rules for an Authenticode result.

A self-signed test certificate produces ``UnknownError`` ("root not trusted") on a PC that
does not trust it, which is the correct state for a test build.  A publishable build must
see ``Valid``, a CA-issued signer and a timestamp.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

BUILD_DIR = Path(__file__).resolve().parents[2] / "build"
sys.path.insert(0, str(BUILD_DIR))

import signed_build  # noqa: E402  (path setup must run first)

BASE = {
    "status": "Valid",
    "signer": "CN=Open Source Developer, O=Open Source Developer",
    "issuer": "CN=Certum Code Signing CA",
    "timestamped": True,
}


def test_self_signed_test_build_accepts_an_untrusted_chain() -> None:
    """A test certificate is signed but untrusted; the test build must still pass."""
    result = dict(BASE, status="UnknownError", issuer=BASE["signer"])
    assert (
        signed_build._verify_result(result, allow_self_signed=True, source="x.dll")
        is result
    )


def test_public_build_rejects_an_untrusted_chain() -> None:
    with pytest.raises(signed_build.SigningError):
        signed_build._verify_result(
            dict(BASE, status="UnknownError"), allow_self_signed=False, source="x.dll"
        )


def test_public_build_rejects_a_self_issued_certificate() -> None:
    with pytest.raises(signed_build.SigningError):
        signed_build._verify_result(
            dict(BASE, issuer=BASE["signer"]), allow_self_signed=False, source="x.dll"
        )


def test_public_build_requires_a_timestamp() -> None:
    with pytest.raises(signed_build.SigningError):
        signed_build._verify_result(
            dict(BASE, timestamped=False), allow_self_signed=False, source="x.dll"
        )


def test_an_already_trusted_file_keeps_its_signature() -> None:
    result = dict(BASE, status="already-valid", timestamped=False)
    assert (
        signed_build._verify_result(result, allow_self_signed=False, source="x.dll")
        is result
    )


def test_a_missing_signer_is_rejected() -> None:
    with pytest.raises(signed_build.SigningError):
        signed_build._verify_result(
            dict(BASE, signer=""), allow_self_signed=False, source="x.dll"
        )
