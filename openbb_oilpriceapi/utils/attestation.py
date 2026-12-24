"""Ed25519 signature receipt extraction and JWKS verification helpers."""

from __future__ import annotations

import base64
import hashlib
import re
from typing import Any

import httpx
from pydantic import BaseModel, Field

from openbb_oilpriceapi.utils.constants import OILPRICEAPI_JWKS_URL

KEY_ID_HEADER = "X-OilPriceAPI-Key-Id"
ALGORITHM_HEADER = "X-OilPriceAPI-Signature-Algorithm"
TIMESTAMP_HEADER = "X-OilPriceAPI-Signature-Timestamp"
CONTENT_SHA256_HEADER = "X-OilPriceAPI-Content-SHA256"
SIGNATURE_HEADER = "X-OilPriceAPI-Signature"
VERIFY_URL_HEADER = "X-OilPriceAPI-Verify-URL"

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_SIGNATURE_RE = re.compile(r"^v1=([A-Za-z0-9_-]+)$")

# Ed25519 curve parameters (RFC 8032 Section 5.1)
_P = (1 << 255) - 19
_L = (1 << 252) + 27742317777372353535851937790883648493
_D = (-121665 * pow(121666, _P - 2, _P)) % _P
_I = pow(2, (_P - 1) // 4, _P)
_BY = (4 * pow(5, _P - 2, _P)) % _P


def _x_recover(y: int) -> int:
    xx = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P) % _P
    x = pow(xx, (_P + 3) // 8, _P)
    if (x * x - xx) % _P != 0:
        x = (x * _I) % _P
    if x % 2 != 0:
        x = _P - x
    return x


_BX = _x_recover(_BY)
_B_POINT = (_BX, _BY, 1, (_BX * _BY) % _P)
_IDENTITY = (0, 1, 1, 0)


def _point_add(
    p1: tuple[int, int, int, int], p2: tuple[int, int, int, int]
) -> tuple[int, int, int, int]:
    x1, y1, z1, t1 = p1
    x2, y2, z2, t2 = p2
    a = ((y1 - x1) * (y2 - x2)) % _P
    b = ((y1 + x1) * (y2 + x2)) % _P
    c = (2 * _D * t1 * t2) % _P
    d = (2 * z1 * z2) % _P
    e = (b - a) % _P
    f = (d - c) % _P
    g = (d + c) % _P
    h = (b + a) % _P
    return (e * f) % _P, (g * h) % _P, (f * g) % _P, (e * h) % _P


def _scalar_mult(
    scalar: int, point: tuple[int, int, int, int]
) -> tuple[int, int, int, int]:
    acc = _IDENTITY
    addend = point
    k = scalar
    while k > 0:
        if k & 1:
            acc = _point_add(acc, addend)
        addend = _point_add(addend, addend)
        k >>= 1
    return acc


def _point_equal(p1: tuple[int, int, int, int], p2: tuple[int, int, int, int]) -> bool:
    x1, y1, z1, _ = p1
    x2, y2, z2, _ = p2
    return (x1 * z2 - x2 * z1) % _P == 0 and (y1 * z2 - y2 * z1) % _P == 0


def _decode_point(raw: bytes) -> tuple[int, int, int, int] | None:
    if len(raw) != 32:
        return None
    y = int.from_bytes(raw, "little") & ((1 << 255) - 1)
    if y >= _P:
        return None
    sign = (raw[31] >> 7) & 1
    u = (y * y - 1) % _P
    v = (_D * y * y + 1) % _P
    x2 = (u * pow(v, _P - 2, _P)) % _P
    if x2 == 0:
        if sign == 1:
            return None
        x = 0
    else:
        x = pow(x2, (_P + 3) // 8, _P)
        if (x * x - x2) % _P != 0:
            x = (x * _I) % _P
        if (x * x - x2) % _P != 0:
            return None
        if (x & 1) != sign:
            x = _P - x
    return x, y, 1, (x * y) % _P


def _verify_ed25519_raw(public_key: bytes, signature: bytes, message: bytes) -> bool:
    """Verify an Ed25519 signature (RFC 8032), using cryptography if available."""
    if len(public_key) != 32 or len(signature) != 64:
        return False

    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (  # type: ignore[import-not-found]
            Ed25519PublicKey,
        )

        Ed25519PublicKey.from_public_bytes(public_key).verify(signature, message)
        return True
    except ImportError:
        pass
    except Exception:  # noqa: BLE001
        return False

    a_point = _decode_point(public_key)
    r_bytes = signature[:32]
    r_point = _decode_point(r_bytes)
    s = int.from_bytes(signature[32:], "little")
    if a_point is None or r_point is None or s >= _L:
        return False

    k = (
        int.from_bytes(
            hashlib.sha512(r_bytes + public_key + message).digest(), "little"
        )
        % _L
    )
    lhs = _scalar_mult(s, _B_POINT)
    rhs = _point_add(r_point, _scalar_mult(k, a_point))
    return _point_equal(lhs, rhs)


def _b64url_decode(value: str) -> bytes | None:
    if not isinstance(value, str) or not value:
        return None
    padding = "=" * (-len(value) % 4)
    try:
        return base64.urlsafe_b64decode(value + padding)
    except Exception:  # noqa: BLE001
        return None


def _get_header_str(headers: Any, name: str) -> str | None:
    if headers is None or not hasattr(headers, "get"):
        return None
    direct = headers.get(name)
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    if hasattr(headers, "items"):
        target = name.lower()
        try:
            for key, value in headers.items():
                if (
                    isinstance(key, str)
                    and key.lower() == target
                    and isinstance(value, str)
                    and value.strip()
                ):
                    return value.strip()
        except Exception:  # noqa: BLE001
            return None
    return None


class SignatureReceipt(BaseModel):
    """Cryptographic Ed25519 attestation metadata from OilPriceAPI headers."""

    key_id: str | None = Field(
        default=None, description="Signing key identifier (X-OilPriceAPI-Key-Id)."
    )
    algorithm: str | None = Field(
        default=None,
        description="Signature algorithm (X-OilPriceAPI-Signature-Algorithm).",
    )
    timestamp: str | None = Field(
        default=None,
        description="UTC signing timestamp (X-OilPriceAPI-Signature-Timestamp).",
    )
    content_sha256: str | None = Field(
        default=None,
        description="Hex SHA-256 of the signed response body (X-OilPriceAPI-Content-SHA256).",
    )
    signature: str = Field(
        description="Versioned Ed25519 signature value (X-OilPriceAPI-Signature)."
    )
    verify_url: str | None = Field(
        default=None,
        description="Public verification endpoint (X-OilPriceAPI-Verify-URL).",
    )

    def canonical_message(self) -> bytes | None:
        """Build the canonical `<timestamp>.<content_sha256>` bytes signed by OilPriceAPI."""
        if not self.timestamp or not self.content_sha256:
            return None
        digest = self.content_sha256.strip().lower()
        if not _SHA256_HEX_RE.match(digest):
            return None
        return f"{self.timestamp.strip()}.{digest}".encode("utf-8")


def extract_signature_receipt(response: Any) -> SignatureReceipt | None:
    """Extract Ed25519 attestation receipt metadata from an HTTP response, if present."""
    headers = getattr(response, "headers", None)
    signature = _get_header_str(headers, SIGNATURE_HEADER)
    if not signature:
        return None
    return SignatureReceipt(
        key_id=_get_header_str(headers, KEY_ID_HEADER),
        algorithm=_get_header_str(headers, ALGORITHM_HEADER),
        timestamp=_get_header_str(headers, TIMESTAMP_HEADER),
        content_sha256=_get_header_str(headers, CONTENT_SHA256_HEADER),
        signature=signature,
        verify_url=_get_header_str(headers, VERIFY_URL_HEADER),
    )


def _decode_signature(signature: str) -> bytes | None:
    match = _SIGNATURE_RE.match(signature.strip())
    if not match:
        return None
    decoded = _b64url_decode(match.group(1))
    if decoded is None or len(decoded) != 64:
        return None
    return decoded


def _candidate_public_keys(jwks: dict[str, Any], key_id: str | None) -> list[bytes]:
    keys = jwks.get("keys")
    if not isinstance(keys, list):
        return []
    candidates: list[bytes] = []
    for entry in keys:
        if not isinstance(entry, dict):
            continue
        if entry.get("kty") != "OKP" or entry.get("crv") != "Ed25519":
            continue
        if key_id is not None and entry.get("kid") != key_id:
            continue
        x_val = entry.get("x")
        if not isinstance(x_val, str):
            continue
        raw_pub = _b64url_decode(x_val)
        if raw_pub is not None and len(raw_pub) == 32:
            candidates.append(raw_pub)
    return candidates


def _verify_against_jwks(
    receipt: SignatureReceipt,
    jwks: dict[str, Any],
    body: bytes | str | None = None,
) -> bool:
    if receipt.algorithm and receipt.algorithm.lower() not in {"ed25519", "eddsa"}:
        return False

    digest = (receipt.content_sha256 or "").strip().lower()
    if not _SHA256_HEX_RE.match(digest):
        return False

    if body is not None:
        raw_body = body.encode("utf-8") if isinstance(body, str) else body
        if hashlib.sha256(raw_body).hexdigest() != digest:
            return False

    message = receipt.canonical_message()
    raw_sig = _decode_signature(receipt.signature)
    if message is None or raw_sig is None:
        return False

    for pub_key in _candidate_public_keys(jwks, receipt.key_id):
        if _verify_ed25519_raw(pub_key, raw_sig, message):
            return True
    return False


def verify_signature_receipt(
    receipt: SignatureReceipt | dict[str, Any],
    *,
    body: bytes | str | None = None,
    jwks: dict[str, Any] | None = None,
    jwks_url: str = OILPRICEAPI_JWKS_URL,
    timeout: float = 10.0,
) -> bool:
    """Verify an OilPriceAPI Ed25519 signature receipt against `/.well-known/jwks.json`.

    Pass `body` (the raw response bytes or string) to verify payload integrity
    alongside the signature. Pass `jwks` to verify offline without an HTTP fetch.
    """
    parsed = (
        receipt
        if isinstance(receipt, SignatureReceipt)
        else SignatureReceipt.model_validate(receipt)
    )
    resolved_jwks = jwks
    if resolved_jwks is None:
        response = httpx.get(jwks_url, timeout=timeout)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            return False
        resolved_jwks = payload
    return _verify_against_jwks(parsed, resolved_jwks, body=body)


async def averify_signature_receipt(
    receipt: SignatureReceipt | dict[str, Any],
    *,
    body: bytes | str | None = None,
    jwks: dict[str, Any] | None = None,
    jwks_url: str = OILPRICEAPI_JWKS_URL,
    client: httpx.AsyncClient | None = None,
    timeout: float = 10.0,
) -> bool:
    """Async version of :func:`verify_signature_receipt`."""
    parsed = (
        receipt
        if isinstance(receipt, SignatureReceipt)
        else SignatureReceipt.model_validate(receipt)
    )
    resolved_jwks = jwks
    if resolved_jwks is None:
        if client is not None:
            response = await client.get(jwks_url)
            response.raise_for_status()
            payload = response.json()
        else:
            async with httpx.AsyncClient(timeout=timeout) as owned_client:
                response = await owned_client.get(jwks_url)
                response.raise_for_status()
                payload = response.json()
        if not isinstance(payload, dict):
            return False
        resolved_jwks = payload
    return _verify_against_jwks(parsed, resolved_jwks, body=body)
