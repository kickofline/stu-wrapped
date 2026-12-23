"""Apple App Attest: proof that a request was made by the real, unmodified Better INFO app.

The app has the phone's Secure Enclave make a key and asks Apple to attest it over the hash of
its request (client_data). Apple only signs for an app with our team and bundle ID, so a script,
or someone's own build of the public source, can't produce one. Steps follow Apple's
"Validating apps that connect to your server".
"""
import base64
import hashlib
import os
from datetime import datetime, timezone

import cbor2
from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

APP_ID = "L45NHVGCXT.com.drewdettmer.betterinfo"
_NONCE = x509.ObjectIdentifier("1.2.840.113635.100.8.2")
_NONCE_DER = bytes.fromhex("3024a1220420")  # SEQUENCE { [1] { OCTET STRING of 32 bytes } }
# https://www.apple.com/certificateauthority/Apple_App_Attestation_Root_CA.pem
ROOT = x509.load_pem_x509_certificate(b"""-----BEGIN CERTIFICATE-----
MIICITCCAaegAwIBAgIQC/O+DvHN0uD7jG5yH2IXmDAKBggqhkjOPQQDAzBSMSYw
JAYDVQQDDB1BcHBsZSBBcHAgQXR0ZXN0YXRpb24gUm9vdCBDQTETMBEGA1UECgwK
QXBwbGUgSW5jLjETMBEGA1UECAwKQ2FsaWZvcm5pYTAeFw0yMDAzMTgxODMyNTNa
Fw00NTAzMTUwMDAwMDBaMFIxJjAkBgNVBAMMHUFwcGxlIEFwcCBBdHRlc3RhdGlv
biBSb290IENBMRMwEQYDVQQKDApBcHBsZSBJbmMuMRMwEQYDVQQIDApDYWxpZm9y
bmlhMHYwEAYHKoZIzj0CAQYFK4EEACIDYgAERTHhmLW07ATaFQIEVwTtT4dyctdh
NbJhFs/Ii2FdCgAHGbpphY3+d8qjuDngIN3WVhQUBHAoMeQ/cLiP1sOUtgjqK9au
Yen1mMEvRq9Sk3Jm5X8U62H+xTD3FE9TgS41o0IwQDAPBgNVHRMBAf8EBTADAQH/
MB0GA1UdDgQWBBSskRBTM72+aEH/pwyp5frq5eWKoTAOBgNVHQ8BAf8EBAMCAQYw
CgYIKoZIzj0EAwMDaAAwZQIwQgFGnByvsiVbpTKwSga0kP0e8EeDS4+sQmTvb7vn
53O5+FRXgeLhpJ06ysC5PrOyAjEAp5U4xDgEgllF7En3VcE3iexZZtKeYnpqtijV
oyFraWVIyd/dganmrduC1bmTBGwD
-----END CERTIFICATE-----
""")


class NotAttested(Exception):
    """The request isn't provably from our app."""


def _environments() -> set[bytes]:
    allowed = {b"appattest".ljust(16, b"\0")}
    if os.environ.get("APP_ATTEST_DEV") == "1":  # apps run from Xcode; never set in production
        allowed.add(b"appattestdevelop")
    return allowed


def verify(attestation: str, key_id: str, client_data: bytes) -> None:
    """Raise NotAttested unless Apple attested this key, for our app, over exactly this client data."""
    try:
        _verify(base64.b64decode(attestation, validate=True), base64.b64decode(key_id, validate=True), client_data)
    except NotAttested:
        raise
    except Exception as exc:  # malformed input of any kind
        raise NotAttested(type(exc).__name__) from exc


def _require(ok: bool, what: str) -> None:
    if not ok:
        raise NotAttested(what)


def _verify(attestation: bytes, key_id: bytes, client_data: bytes) -> None:
    statement = cbor2.loads(attestation)
    _require(statement["fmt"] == "apple-appattest", "format")
    auth = statement["authData"]
    leaf, issuer = (x509.load_der_x509_certificate(der) for der in statement["attStmt"]["x5c"])

    now = datetime.now(timezone.utc)
    for certificate, signer in ((leaf, issuer), (issuer, ROOT)):
        certificate.verify_directly_issued_by(signer)
        _require(certificate.not_valid_before_utc <= now <= certificate.not_valid_after_utc, "certificate dates")
    _require(issuer.extensions.get_extension_for_class(x509.BasicConstraints).value.ca, "issuer")

    nonce = hashlib.sha256(auth + hashlib.sha256(client_data).digest()).digest()
    _require(leaf.extensions.get_extension_for_oid(_NONCE).value.value == _NONCE_DER + nonce, "nonce")

    point = leaf.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    _require(hashlib.sha256(point).digest() == key_id, "key")
    _require(auth[:32] == hashlib.sha256(APP_ID.encode()).digest(), "app")
    _require(auth[33:37] == b"\0\0\0\0", "counter")
    _require(auth[37:53] in _environments(), "environment")
    _require(auth[55:55 + int.from_bytes(auth[53:55], "big")] == key_id, "credential")
