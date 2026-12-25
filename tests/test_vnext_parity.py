"""Tests for vNext OilPriceAPI parity features: as_of, futures, well-production/drilling,
402 checkout/credit-pack surfacing, X-OilPriceAPI-Billing-Status warnings, and Ed25519 receipts."""

from __future__ import annotations

import base64
from datetime import date, datetime, timezone
import hashlib
import json
from unittest.mock import AsyncMock, patch
import warnings

import httpx
from pydantic import ValidationError
import pytest
import respx

from openbb_oilpriceapi.models import (
    BillingWarning,
    EntitlementError,
    OilDrillingFetcher,
    OilDrillingQueryParams,
    OilFuturesFetcher,
    OilFuturesQueryParams,
    OilHistoricalFetcher,
    OilHistoricalQueryParams,
    OilPriceAPIFetcher,
    OilPriceAPIQueryParams,
    OilWellProductionFetcher,
    OilWellProductionQueryParams,
    ResponseSchemaError,
    SignatureReceipt,
    averify_signature_receipt,
    verify_signature_receipt,
)
from openbb_oilpriceapi.utils.attestation import (
    _B_POINT,
    _L,
    _P,
    _scalar_mult,
    _verify_ed25519_raw,
)
from openbb_oilpriceapi.utils.constants import OILPRICEAPI_JWKS_URL


def _encode_point(point: tuple[int, int, int, int]) -> bytes:
    x, y, z, _ = point
    z_inv = pow(z, _P - 2, _P)
    x_aff = (x * z_inv) % _P
    y_aff = (y * z_inv) % _P
    encoded = bytearray(y_aff.to_bytes(32, "little"))
    encoded[31] |= (x_aff & 1) << 7
    return bytes(encoded)


def _ed25519_keypair_and_sign(seed: bytes, message: bytes) -> tuple[bytes, bytes]:
    """Deterministic RFC 8032 Ed25519 signing helper for tests."""
    h = hashlib.sha512(seed).digest()
    a_bytes = bytearray(h[:32])
    a_bytes[0] &= 248
    a_bytes[31] &= 127
    a_bytes[31] |= 64
    a = int.from_bytes(a_bytes, "little")
    pub = _encode_point(_scalar_mult(a, _B_POINT))

    r = int.from_bytes(hashlib.sha512(h[32:] + message).digest(), "little") % _L
    r_bytes = _encode_point(_scalar_mult(r, _B_POINT))
    k = int.from_bytes(hashlib.sha512(r_bytes + pub + message).digest(), "little") % _L
    s = (r + k * a) % _L
    return pub, r_bytes + s.to_bytes(32, "little")


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _signed_response(
    url: str,
    payload: dict,
    *,
    kid: str = "opa-ed25519-2026-v1",
    timestamp: str = "2026-10-15T12:00:00Z",
    extra_headers: dict[str, str] | None = None,
) -> tuple[httpx.Response, dict, bytes]:
    seed = bytes.fromhex(
        "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60"
    )
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    digest = hashlib.sha256(body).hexdigest()
    canonical = f"{timestamp}.{digest}".encode("utf-8")
    pub, sig = _ed25519_keypair_and_sign(seed, canonical)

    headers = {
        "Content-Type": "application/json",
        "X-OilPriceAPI-Key-Id": kid,
        "X-OilPriceAPI-Signature-Algorithm": "Ed25519",
        "X-OilPriceAPI-Signature-Timestamp": timestamp,
        "X-OilPriceAPI-Content-SHA256": digest,
        "X-OilPriceAPI-Signature": f"v1={_b64url(sig)}",
        "X-OilPriceAPI-Verify-URL": "https://www.oilpriceapi.com/verify",
    }
    if extra_headers:
        headers.update(extra_headers)

    jwks = {
        "keys": [
            {
                "kty": "OKP",
                "crv": "Ed25519",
                "alg": "EdDSA",
                "use": "sig",
                "kid": kid,
                "x": _b64url(pub),
            }
        ]
    }
    response = httpx.Response(
        200,
        content=body,
        headers=headers,
        request=httpx.Request("GET", url),
    )
    return response, jwks, body


def _patched_client(response: httpx.Response) -> AsyncMock:
    client = AsyncMock()
    client.get.return_value = response
    client.__aenter__.return_value = client
    client.__aexit__.return_value = None
    return client


class TestAsOfPointInTime:
    """Point-in-time vintage (`as_of`) validation and forwarding."""

    def test_as_of_accepts_iso_strings_date_and_datetime(self):
        assert (
            OilHistoricalQueryParams(symbol="WTI", as_of="2026-06-02").as_of
            == "2026-06-02"
        )
        assert (
            OilHistoricalQueryParams(symbol="WTI", as_of="2026-06-02T14:30:00Z").as_of
            == "2026-06-02T14:30:00Z"
        )
        assert (
            OilHistoricalQueryParams(symbol="WTI", as_of=date(2026, 6, 2)).as_of
            == "2026-06-02"
        )
        assert (
            OilPriceAPIQueryParams(
                symbol="WTI",
                as_of=datetime(2026, 6, 2, 14, 30, tzinfo=timezone.utc),
            ).as_of
            == "2026-06-02T14:30:00Z"
        )

    @pytest.mark.parametrize("bad_value", ["not-a-date", "", "2026-13-45", True])
    def test_as_of_rejects_invalid_values(self, bad_value):
        with pytest.raises(ValidationError):
            OilHistoricalQueryParams(symbol="WTI", as_of=bad_value)

    @pytest.mark.asyncio
    async def test_historical_forwards_as_of_query_param(self):
        url = "https://api.oilpriceapi.com/v1/prices/past_month?by_code=WTI_USD&as_of=2026-06-02"
        response = httpx.Response(
            200,
            json={
                "data": {
                    "prices": [
                        {
                            "code": "WTI_USD",
                            "price": 71.25,
                            "currency": "USD",
                            "unit": "per barrel",
                            "created_at": "2026-06-01T12:00:00Z",
                        }
                    ]
                }
            },
            request=httpx.Request("GET", url),
        )
        client = _patched_client(response)
        query = OilHistoricalQueryParams(
            symbol="WTI", period="past_month", as_of="2026-06-02"
        )

        with patch("httpx.AsyncClient", return_value=client):
            raw = await OilHistoricalFetcher.aextract_data(
                query, {"api_key": "test_key"}
            )

        requested_url = client.get.call_args.args[0]
        assert "by_code=WTI_USD" in requested_url
        assert "as_of=2026-06-02" in requested_url

        records = OilHistoricalFetcher.transform_data(query, raw)
        assert records[0].as_of == "2026-06-02"

    @pytest.mark.asyncio
    async def test_latest_forwards_as_of_query_param(self):
        url = "https://api.oilpriceapi.com/v1/prices/latest?by_code=BRENT_CRUDE_USD&as_of=2026-06-02T00%3A00%3A00Z"
        response = httpx.Response(
            200,
            json={
                "data": {
                    "code": "BRENT_CRUDE_USD",
                    "price": 75.4,
                    "currency": "USD",
                    "unit": "barrel",
                    "created_at": "2026-06-01T23:00:00Z",
                }
            },
            request=httpx.Request("GET", url),
        )
        client = _patched_client(response)
        query = OilPriceAPIQueryParams(symbol="BRENT", as_of="2026-06-02T00:00:00Z")

        with patch("httpx.AsyncClient", return_value=client):
            raw = await OilPriceAPIFetcher.aextract_data(query, {"api_key": "test_key"})

        requested_url = client.get.call_args.args[0]
        assert "by_code=BRENT_CRUDE_USD" in requested_url
        assert "as_of=2026-06-02T00%3A00%3A00Z" in requested_url
        records = OilPriceAPIFetcher.transform_data(query, raw)
        assert records[0].as_of == "2026-06-02T00:00:00Z"


class TestPaymentRequiredAndBillingWarnings:
    """402 checkout_url / credit_pack_checkout_url & X-OilPriceAPI-Billing-Status warnings."""

    @pytest.mark.asyncio
    async def test_402_surfaces_direct_checkout_and_credit_pack_urls(self):
        url = "https://api.oilpriceapi.com/v1/prices/latest?by_code=WTI_USD"
        response = httpx.Response(
            402,
            json={
                "error_code": "PAYMENT_REQUIRED",
                "message": "Monthly allowance exhausted.",
                "checkout_url": "https://checkout.oilpriceapi.com/plan/pro",
                "credit_pack_checkout_url": "https://checkout.oilpriceapi.com/credits/10k",
                "upgrade_url": "https://www.oilpriceapi.com/pricing",
            },
            headers={
                "X-OilPriceAPI-Billing-Status": "payment_failed",
                "X-OilPriceAPI-Billing-Action": "https://www.oilpriceapi.com/billing/portal",
            },
            request=httpx.Request("GET", url),
        )
        client = _patched_client(response)

        with (
            patch("httpx.AsyncClient", return_value=client),
            pytest.warns(BillingWarning, match="payment_failed"),
            pytest.raises(EntitlementError) as exc_info,
        ):
            await OilPriceAPIFetcher.aextract_data(
                OilPriceAPIQueryParams(symbol="WTI"), {"api_key": "test_key"}
            )

        err = exc_info.value
        assert err.status_code == 402
        assert err.error_code == "PAYMENT_REQUIRED"
        assert err.checkout_url == "https://checkout.oilpriceapi.com/plan/pro"
        assert (
            err.credit_pack_checkout_url
            == "https://checkout.oilpriceapi.com/credits/10k"
        )
        assert err.billing_status == "payment_failed"
        assert err.billing_action_url == "https://www.oilpriceapi.com/billing/portal"
        assert "Checkout: https://checkout.oilpriceapi.com/plan/pro" in str(err)
        assert "Credit pack: https://checkout.oilpriceapi.com/credits/10k" in str(err)
        assert "Billing status: payment_failed" in str(err)

    @pytest.mark.asyncio
    async def test_402_extracts_nested_checkout_urls_from_upgrade_options(self):
        url = "https://api.oilpriceapi.com/v1/prices/past_year?by_code=WTI_USD"
        response = httpx.Response(
            402,
            json={
                "error_code": "TRIAL_EXPIRED",
                "message": "Your trial has ended.",
                "upgrade_options": [
                    {
                        "plan": "developer",
                        "checkout_url": "https://www.oilpriceapi.com/checkout?plan=developer",
                    }
                ],
                "options": {
                    "credits": {
                        "checkout_url": "https://www.oilpriceapi.com/credits?pack=starter"
                    }
                },
            },
            request=httpx.Request("GET", url),
        )
        client = _patched_client(response)

        with (
            patch("httpx.AsyncClient", return_value=client),
            pytest.raises(EntitlementError) as exc_info,
        ):
            await OilHistoricalFetcher.aextract_data(
                OilHistoricalQueryParams(symbol="WTI", period="past_year"),
                {"api_key": "test_key"},
            )

        err = exc_info.value
        assert err.checkout_url == "https://www.oilpriceapi.com/checkout?plan=developer"
        assert (
            err.credit_pack_checkout_url
            == "https://www.oilpriceapi.com/credits?pack=starter"
        )

    @pytest.mark.asyncio
    async def test_200_emits_billing_warning_for_past_due_header(self):
        url = "https://api.oilpriceapi.com/v1/prices/latest?by_code=WTI_USD"
        response = httpx.Response(
            200,
            json={
                "data": {
                    "code": "WTI_USD",
                    "price": 73.1,
                    "currency": "USD",
                    "unit": "barrel",
                    "created_at": "2026-10-15T12:00:00Z",
                }
            },
            headers={
                "X-OilPriceAPI-Billing-Status": "past_due",
                "X-OilPriceAPI-Billing-Action": "https://www.oilpriceapi.com/billing/portal",
            },
            request=httpx.Request("GET", url),
        )
        client = _patched_client(response)

        with (
            patch("httpx.AsyncClient", return_value=client),
            pytest.warns(BillingWarning, match="past_due") as captured,
        ):
            raw = await OilPriceAPIFetcher.aextract_data(
                OilPriceAPIQueryParams(symbol="WTI"), {"api_key": "test_key"}
            )

        assert len(raw) == 1
        assert "billing/portal" in str(captured[0].message)

    @pytest.mark.asyncio
    async def test_200_does_not_warn_for_benign_billing_status(self):
        url = "https://api.oilpriceapi.com/v1/prices/latest?by_code=WTI_USD"
        response = httpx.Response(
            200,
            json={
                "data": {
                    "code": "WTI_USD",
                    "price": 73.1,
                    "currency": "USD",
                    "unit": "barrel",
                    "created_at": "2026-10-15T12:00:00Z",
                }
            },
            headers={"X-OilPriceAPI-Billing-Status": "active"},
            request=httpx.Request("GET", url),
        )
        client = _patched_client(response)

        with (
            patch("httpx.AsyncClient", return_value=client),
            warnings.catch_warnings(record=True) as recorded,
        ):
            warnings.simplefilter("always", BillingWarning)
            await OilPriceAPIFetcher.aextract_data(
                OilPriceAPIQueryParams(symbol="WTI"), {"api_key": "test_key"}
            )

        assert [w for w in recorded if issubclass(w.category, BillingWarning)] == []


class TestEd25519SignatureReceipt:
    """Ed25519 signature receipt metadata attachment and JWKS verification."""

    def test_rfc8032_test_vector_1(self):
        """Verify our Ed25519 verifier against RFC 8032 Section 7.1 Vector 1 (empty msg)."""
        pub = bytes.fromhex(
            "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a"
        )
        sig = bytes.fromhex(
            "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
            "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"
        )
        assert _verify_ed25519_raw(pub, sig, b"") is True
        tampered = bytes([sig[0] ^ 1]) + sig[1:]
        assert _verify_ed25519_raw(pub, tampered, b"") is False

    @pytest.mark.asyncio
    async def test_fetcher_attaches_receipt_and_verifies_against_jwks(self):
        url = "https://api.oilpriceapi.com/v1/prices/latest?by_code=WTI_USD"
        payload = {
            "status": "success",
            "data": {
                "code": "WTI_USD",
                "price": 74.2,
                "currency": "USD",
                "unit": "barrel",
                "created_at": "2026-10-15T12:00:00Z",
            },
        }
        response, jwks, raw_body = _signed_response(url, payload)
        client = _patched_client(response)
        query = OilPriceAPIQueryParams(symbol="WTI")

        with patch("httpx.AsyncClient", return_value=client):
            extracted = await OilPriceAPIFetcher.aextract_data(
                query, {"api_key": "test_key"}
            )

        records = OilPriceAPIFetcher.transform_data(query, extracted)
        receipt = records[0].signature_receipt
        assert isinstance(receipt, SignatureReceipt)
        assert receipt.key_id == "opa-ed25519-2026-v1"
        assert receipt.algorithm == "Ed25519"
        assert receipt.signature.startswith("v1=")
        assert receipt.verify_url == "https://www.oilpriceapi.com/verify"

        assert verify_signature_receipt(receipt, body=raw_body, jwks=jwks) is True
        assert verify_signature_receipt(receipt, jwks=jwks) is True
        assert (
            verify_signature_receipt(receipt, body=raw_body + b" ", jwks=jwks) is False
        )
        assert (
            verify_signature_receipt(receipt, body=raw_body, jwks={"keys": []}) is False
        )

    @pytest.mark.asyncio
    async def test_verify_helpers_fetch_well_known_jwks(self):
        url = "https://api.oilpriceapi.com/v1/prices/latest?by_code=WTI_USD"
        _, jwks, raw_body = _signed_response(url, {"status": "success", "data": {}})
        response, _, _ = _signed_response(url, {"status": "success", "data": {}})
        receipt = SignatureReceipt(
            key_id=response.headers["X-OilPriceAPI-Key-Id"],
            algorithm=response.headers["X-OilPriceAPI-Signature-Algorithm"],
            timestamp=response.headers["X-OilPriceAPI-Signature-Timestamp"],
            content_sha256=response.headers["X-OilPriceAPI-Content-SHA256"],
            signature=response.headers["X-OilPriceAPI-Signature"],
            verify_url=response.headers["X-OilPriceAPI-Verify-URL"],
        )

        with respx.mock:
            route = respx.get(OILPRICEAPI_JWKS_URL).mock(
                return_value=httpx.Response(200, json=jwks)
            )
            assert verify_signature_receipt(receipt, body=raw_body) is True
            assert await averify_signature_receipt(receipt, body=raw_body) is True
            assert route.call_count == 2


class TestOilFuturesFetcher:
    """Tests for OilFuturesFetcher (latest contracts and forward curves)."""

    def test_symbol_and_slug_validation(self):
        assert OilFuturesQueryParams(symbol="brent").symbol == "BRENT"
        assert OilFuturesQueryParams(symbol="ice-wti").symbol == "WTI"
        assert OilFuturesQueryParams(symbol="natural-gas").symbol == "NG"
        with pytest.raises(ValidationError):
            OilFuturesQueryParams(symbol="UNKNOWN_FUTURES")

    @pytest.mark.asyncio
    async def test_fetch_latest_futures_with_receipt(self):
        url = "https://api.oilpriceapi.com/v1/futures/ice-brent"
        payload = {
            "commodity": "BRENT_FUTURES",
            "source": "ICE",
            "contracts": [
                {
                    "code": "BRENT_M1",
                    "contract_month": "2026-12",
                    "last_price": 76.45,
                    "currency": "USD",
                    "settlement_date": "2026-10-15",
                    "open": 75.8,
                    "high": 76.9,
                    "low": 75.5,
                    "close": 76.45,
                    "volume": 124500,
                    "updated_at": "2026-10-15T15:00:00Z",
                    "collected_at": "2026-10-15T15:01:00Z",
                    "source_observed_at": "2026-10-15T14:59:00Z",
                }
            ],
        }
        response, jwks, raw_body = _signed_response(url, payload)
        client = _patched_client(response)
        query = OilFuturesQueryParams(symbol="BRENT")

        with patch("httpx.AsyncClient", return_value=client):
            raw = await OilFuturesFetcher.aextract_data(query, {"api_key": "test_key"})

        assert client.get.call_args.args[0] == url
        records = OilFuturesFetcher.transform_data(query, raw)
        assert len(records) == 1
        assert records[0].symbol == "BRENT"
        assert records[0].contract_code == "BRENT_M1"
        assert records[0].price == 76.45
        assert records[0].source == "ICE"
        assert records[0].signature_receipt is not None
        assert (
            verify_signature_receipt(
                records[0].signature_receipt, body=raw_body, jwks=jwks
            )
            is True
        )

    @pytest.mark.asyncio
    async def test_fetch_futures_curve_with_date(self):
        url = "https://api.oilpriceapi.com/v1/futures/ice-wti/curve?date=2026-10-15"
        response = httpx.Response(
            200,
            json={
                "currency": "USD",
                "curve": [
                    {
                        "code": "WTI_M1",
                        "contract_month": "2026-12",
                        "price": 72.10,
                    },
                    {
                        "code": "WTI_M2",
                        "contract_month": "2027-01",
                        "price": 71.85,
                    },
                ],
            },
            request=httpx.Request("GET", url),
        )
        client = _patched_client(response)
        query = OilFuturesQueryParams(symbol="WTI", view="curve", date="2026-10-15")

        with patch("httpx.AsyncClient", return_value=client):
            raw = await OilFuturesFetcher.aextract_data(query, {"api_key": "test_key"})

        assert client.get.call_args.args[0] == url
        records = OilFuturesFetcher.transform_data(query, raw)
        assert [r.contract_code for r in records] == ["WTI_M1", "WTI_M2"]
        assert records[1].price == 71.85

    @pytest.mark.asyncio
    @pytest.mark.parametrize("view", ["latest", "curve"])
    @pytest.mark.parametrize(
        "symbol,slug,currency,unit",
        [
            ("NBP", "nbp-gas", "GBp", "pence per therm"),
            ("irish-power", "irish-power", "EUR", "EUR per MWh"),
        ],
    )
    async def test_settlement_curves_use_the_base_route(
        self, view, symbol, slug, currency, unit
    ):
        url = f"https://api.oilpriceapi.com/v1/futures/{slug}?date=2026-12-23"
        response = httpx.Response(
            200,
            json={
                "currency": currency,
                "unit": unit,
                "trade_date": "2026-12-23",
                "contracts": [
                    {
                        "contract": "2027-Q1",
                        "period": "quarter",
                        "delivery_start": "2027-01-01",
                        "delivery_end": "2027-03-31",
                        "settlement": 161.73,
                        "derived": True,
                    }
                ],
            },
            request=httpx.Request("GET", url),
        )
        client = _patched_client(response)
        query = OilFuturesQueryParams(symbol=symbol, view=view, date="2026-12-23")

        with patch("httpx.AsyncClient", return_value=client):
            raw = await OilFuturesFetcher.aextract_data(query, {"api_key": "test_key"})

        assert client.get.call_args.args[0] == url
        (record,) = OilFuturesFetcher.transform_data(query, raw)
        assert record.contract_code == "2027-Q1"
        assert record.price == record.settlement == 161.73
        assert record.currency == currency
        assert record.unit == unit
        assert record.settlement_date == "2026-12-23"
        assert (record.period, record.derived) == ("quarter", True)
        assert record.delivery_end == "2027-03-31"

    @pytest.mark.parametrize("symbol", ["NBP", "irish-power"])
    def test_settlement_curves_refuse_as_of(self, symbol):
        """The route has no vintage support, so as_of would return today's curve."""
        with pytest.raises(ValueError, match="use date"):
            OilFuturesQueryParams(symbol=symbol, as_of="2026-12-01T00:00:00Z")

    def test_other_futures_still_accept_as_of(self):
        query = OilFuturesQueryParams(symbol="BRENT", as_of="2026-12-01T00:00:00Z")
        assert query.as_of


class TestOilWellProductionFetcher:
    """Tests for OilWellProductionFetcher (state summary, state history, well detail)."""

    def test_query_validation(self):
        assert OilWellProductionQueryParams(state_code="tx").state_code == "TX"
        assert (
            OilWellProductionQueryParams(api_number="42-301-35123-00-00").api_number
            == "42301351230000"
        )
        with pytest.raises(ValidationError):
            OilWellProductionQueryParams(state_code="TX", api_number="42301351230000")
        with pytest.raises(ValidationError):
            OilWellProductionQueryParams(period="2026-13")

    @pytest.mark.asyncio
    async def test_fetch_state_summary(self):
        url = "https://api.oilpriceapi.com/v1/well-production/states?period=2026-04"
        response = httpx.Response(
            200,
            json={
                "status": "success",
                "data": {
                    "period": "2026-04",
                    "count": 2,
                    "states": [
                        {
                            "state": "TX",
                            "period": "2026-04",
                            "oil_bbl": 170500000,
                            "oil_bpd": 5683333,
                            "gas_mcf": 1025000000,
                            "boe": 341333333,
                        },
                        {
                            "state": "NM",
                            "period": "2026-04",
                            "oil_bbl": 62000000,
                            "oil_bpd": 2066667,
                            "gas_mcf": 310000000,
                            "boe": 113666667,
                        },
                    ],
                },
            },
            request=httpx.Request("GET", url),
        )
        client = _patched_client(response)
        query = OilWellProductionQueryParams(period="2026-04")

        with patch("httpx.AsyncClient", return_value=client):
            raw = await OilWellProductionFetcher.aextract_data(
                query, {"api_key": "test_key"}
            )

        assert client.get.call_args.args[0] == url
        records = OilWellProductionFetcher.transform_data(query, raw)
        assert len(records) == 2
        assert records[0].state == "TX"
        assert records[0].oil_bbl == 170500000.0
        assert records[1].state == "NM"

    @pytest.mark.asyncio
    async def test_fetch_well_detail_by_api_number(self):
        url = "https://api.oilpriceapi.com/v1/well-production/wells/42301351230000"
        response = httpx.Response(
            200,
            json={
                "status": "success",
                "data": {
                    "api_number": "42301351230000",
                    "operator": "PERMIAN RESOURCES",
                    "well_name": "UNIVERSITY 20-1H",
                    "state": "TX",
                    "data": [
                        {
                            "period": "2026-03",
                            "oil_bbl": 18500,
                            "gas_mcf": 42000,
                            "water_bbl": 29000,
                            "boe": 25500,
                            "days_producing": 31,
                            "granularity": "well",
                            "source": "TX RRC",
                        }
                    ],
                },
            },
            request=httpx.Request("GET", url),
        )
        client = _patched_client(response)
        query = OilWellProductionQueryParams(api_number="42-301-35123-00-00")

        with patch("httpx.AsyncClient", return_value=client):
            raw = await OilWellProductionFetcher.aextract_data(
                query, {"api_key": "test_key"}
            )

        assert client.get.call_args.args[0] == url
        records = OilWellProductionFetcher.transform_data(query, raw)
        assert records[0].api_number == "42301351230000"
        assert records[0].operator == "PERMIAN RESOURCES"
        assert records[0].well_name == "UNIVERSITY 20-1H"
        assert records[0].days_producing == 31


class TestOilDrillingFetcher:
    """Tests for OilDrillingFetcher across drilling-intelligence datasets."""

    @pytest.mark.asyncio
    async def test_fetch_frac_spreads_with_period(self):
        url = "https://api.oilpriceapi.com/v1/drilling-intelligence/frac-spreads?period=past_month"
        response = httpx.Response(
            200,
            json={
                "status": "success",
                "data": {
                    "frac_spreads": [
                        {
                            "code": "US_FRAC_SPREAD_COUNT",
                            "name": "US Frac Spread Count",
                            "basin": "US",
                            "value": 248,
                            "unit": "spreads",
                            "updated_at": "2026-10-15T00:00:00Z",
                            "source": "Primary Vision",
                        }
                    ]
                },
            },
            request=httpx.Request("GET", url),
        )
        client = _patched_client(response)
        query = OilDrillingQueryParams(dataset="frac_spreads", period="past_month")

        with patch("httpx.AsyncClient", return_value=client):
            raw = await OilDrillingFetcher.aextract_data(query, {"api_key": "test_key"})

        assert client.get.call_args.args[0] == url
        records = OilDrillingFetcher.transform_data(query, raw)
        assert len(records) == 1
        assert records[0].dataset == "frac_spreads"
        assert records[0].code == "US_FRAC_SPREAD_COUNT"
        assert records[0].value == 248.0

    @pytest.mark.asyncio
    async def test_fetch_well_permits_with_filters(self):
        url = "https://api.oilpriceapi.com/v1/drilling-intelligence/well-permits?state_code=TX&days=30&per_page=25&page=1"
        response = httpx.Response(
            200,
            json={
                "status": "success",
                "data": {
                    "permits": [
                        {
                            "api_number": "42301351230000",
                            "state_code": "TX",
                            "operator_name": "EOG RESOURCES",
                            "well_name": "DELAWARE 1H",
                            "permit_date": "2026-10-10",
                            "basin": "Permian",
                        }
                    ]
                },
            },
            request=httpx.Request("GET", url),
        )
        client = _patched_client(response)
        query = OilDrillingQueryParams(
            dataset="well_permits", state_code="tx", days=30, per_page=25, page=1
        )

        with patch("httpx.AsyncClient", return_value=client):
            raw = await OilDrillingFetcher.aextract_data(query, {"api_key": "test_key"})

        assert client.get.call_args.args[0] == url
        records = OilDrillingFetcher.transform_data(query, raw)
        assert records[0].api_number == "42301351230000"
        assert records[0].operator == "EOG RESOURCES"
        assert records[0].permit_date == "2026-10-10"

    @pytest.mark.asyncio
    async def test_fetch_summary_and_empty_rejection(self):
        url = "https://api.oilpriceapi.com/v1/drilling-intelligence/summary"
        response = httpx.Response(
            200,
            json={
                "status": "success",
                "data": {
                    "rig_count": 585,
                    "frac_spreads": {"national_count": 248},
                    "last_updated": "2026-10-15T12:00:00Z",
                },
            },
            request=httpx.Request("GET", url),
        )
        client = _patched_client(response)
        query = OilDrillingQueryParams(dataset="summary")

        with patch("httpx.AsyncClient", return_value=client):
            raw = await OilDrillingFetcher.aextract_data(query, {"api_key": "test_key"})

        records = OilDrillingFetcher.transform_data(query, raw)
        by_code = {r.code: r.value for r in records}
        assert by_code["rig_count"] == 585.0
        assert by_code["frac_spreads"] == 248.0

        empty_resp = httpx.Response(
            200,
            json={"status": "success", "data": {}},
            request=httpx.Request("GET", url),
        )
        with (
            patch("httpx.AsyncClient", return_value=_patched_client(empty_resp)),
            pytest.raises(ResponseSchemaError),
        ):
            await OilDrillingFetcher.aextract_data(query, {"api_key": "test_key"})
