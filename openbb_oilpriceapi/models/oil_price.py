"""OilPriceAPI Oil Price model and fetcher."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import date as date_type, datetime, timezone
from email.utils import parsedate_to_datetime
from math import isfinite
from typing import Any
from urllib.parse import urlencode
import warnings

import httpx
from openbb_core.provider.abstract.data import Data
from openbb_core.provider.abstract.fetcher import Fetcher
from openbb_core.provider.abstract.query_params import QueryParams
from pydantic import Field, field_validator
from openbb_oilpriceapi.utils.attestation import (
    SignatureReceipt,
    _get_header_str,
    extract_signature_receipt,
)
from openbb_oilpriceapi.utils.constants import (
    AVAILABLE_SYMBOLS,
    OILPRICEAPI_BASE_URL,
    REVERSE_SYMBOL_MAPPING,
    SYMBOL_MAPPING,
)
from openbb_oilpriceapi.utils.telemetry import build_request_headers

BILLING_STATUS_HEADER = "X-OilPriceAPI-Billing-Status"
BILLING_ACTION_HEADER = "X-OilPriceAPI-Billing-Action"
_BENIGN_BILLING_STATUSES = frozenset({"none", "ok", "active"})


class BillingWarning(UserWarning):
    """Warning emitted when OilPriceAPI returns an X-OilPriceAPI-Billing-Status header."""


class OilPriceAPIError(Exception):
    """Base exception for OilPriceAPI errors."""

    pass


class AuthenticationError(OilPriceAPIError):
    """Raised when API key is invalid or missing."""

    pass


def _first_str(*values: Any) -> str | None:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _extract_checkout_urls(body: dict[str, Any]) -> tuple[str | None, str | None]:
    """Extract subscription checkout_url and credit_pack_checkout_url from a response body."""
    recommended_plan = body.get("recommended_plan")
    options = body.get("options")
    upgrade_option = options.get("upgrade") if isinstance(options, dict) else None
    upgrade_options = body.get("upgrade_options")
    first_upgrade_option = (
        upgrade_options[0]
        if isinstance(upgrade_options, list)
        and upgrade_options
        and isinstance(upgrade_options[0], dict)
        else None
    )

    checkout_url = _first_str(
        body.get("checkout_url"),
        recommended_plan.get("checkout_url")
        if isinstance(recommended_plan, dict)
        else None,
        upgrade_option.get("checkout_url")
        if isinstance(upgrade_option, dict)
        else None,
        upgrade_option.get("url") if isinstance(upgrade_option, dict) else None,
        first_upgrade_option.get("checkout_url")
        if isinstance(first_upgrade_option, dict)
        else None,
    )

    credits_block = body.get("credits")
    credit_pack_block = body.get("credit_pack")
    options_credits = options.get("credits") if isinstance(options, dict) else None
    options_credit_pack = (
        options.get("credit_pack") if isinstance(options, dict) else None
    )

    credit_pack_checkout_url = _first_str(
        body.get("credit_pack_checkout_url"),
        options_credit_pack.get("checkout_url")
        if isinstance(options_credit_pack, dict)
        else None,
        options_credits.get("checkout_url")
        if isinstance(options_credits, dict)
        else None,
        options_credits.get("url") if isinstance(options_credits, dict) else None,
        credit_pack_block.get("checkout_url")
        if isinstance(credit_pack_block, dict)
        else None,
        credits_block.get("checkout_url") if isinstance(credits_block, dict) else None,
    )

    return checkout_url, credit_pack_checkout_url


def emit_billing_warning(response: Any) -> tuple[str | None, str | None]:
    """Read X-OilPriceAPI-Billing-Status / Action headers and emit a BillingWarning."""
    headers = getattr(response, "headers", None)
    status = _get_header_str(headers, BILLING_STATUS_HEADER)
    action_url = _get_header_str(headers, BILLING_ACTION_HEADER)
    if status and status.lower() not in _BENIGN_BILLING_STATUSES:
        message = f"OilPriceAPI billing status warning: {status}."
        if action_url:
            message += f" Resolve at: {action_url}"
        warnings.warn(message, BillingWarning, stacklevel=3)
    return status, action_url


def normalize_as_of(value: Any) -> str | None:
    """Validate and normalize an ISO-8601 `as_of` point-in-time parameter."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(
            "Invalid as_of value. Use ISO-8601 date or UTC datetime, e.g. 2026-06-02 or 2026-06-02T00:00:00Z."
        )
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        return value.isoformat()
    if isinstance(value, date_type):
        return value.isoformat()
    if not isinstance(value, str) or not value.strip():
        raise ValueError(
            "Invalid as_of value. Use ISO-8601 date or UTC datetime, e.g. 2026-06-02 or 2026-06-02T00:00:00Z."
        )
    cleaned = value.strip()
    try:
        if "T" in cleaned or "t" in cleaned or " " in cleaned:
            datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
        else:
            date_type.fromisoformat(cleaned)
    except ValueError as exc:
        raise ValueError(
            f"Invalid as_of '{value}'. Use ISO-8601 date or UTC datetime, e.g. 2026-06-02 or 2026-06-02T00:00:00Z."
        ) from exc
    return cleaned


def attach_signature_receipt(
    records: list[dict[str, Any]], receipt: SignatureReceipt | None
) -> list[dict[str, Any]]:
    """Attach Ed25519 receipt metadata to extracted records when present."""
    if receipt is None:
        return records
    dumped = receipt.model_dump()
    return [{**record, "_signature_receipt": dumped} for record in records]


def parse_signature_receipt(item: dict[str, Any]) -> SignatureReceipt | None:
    """Parse attached signature receipt metadata from a raw record dict."""
    raw = item.get("_signature_receipt") or item.get("signature_receipt")
    if raw is None:
        return None
    if isinstance(raw, SignatureReceipt):
        return raw
    if isinstance(raw, dict):
        return SignatureReceipt.model_validate(raw)
    return None


class RateLimitError(OilPriceAPIError):
    """Raised when rate limit is exceeded.

    ``durable`` is True when the account's quota or trial is exhausted; those
    429s cannot succeed on retry. ``retry_after`` is the server's Retry-After in
    seconds, when it sent a parseable one.
    """

    def __init__(
        self,
        message: str,
        *,
        error_code: str | None = None,
        retry_after: float | None = None,
        retry_after_header_present: bool = False,
        upgrade_url: str | None = None,
        checkout_url: str | None = None,
        credit_pack_checkout_url: str | None = None,
        billing_status: str | None = None,
        billing_action_url: str | None = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.retry_after = retry_after
        self.retry_after_header_present = retry_after_header_present
        self.upgrade_url = upgrade_url
        self.checkout_url = checkout_url
        self.credit_pack_checkout_url = credit_pack_checkout_url
        self.billing_status = billing_status
        self.billing_action_url = billing_action_url

    @property
    def durable(self) -> bool:
        return self.error_code in DURABLE_QUOTA_ERROR_CODES

    @classmethod
    def from_response(cls, response: Any) -> "RateLimitError":
        """Build the error from a 429 response's body and Retry-After header."""
        try:
            body = response.json()
        except Exception:  # noqa: BLE001 - any unreadable body is "no detail"
            body = None
        if not isinstance(body, dict):
            body = {}
        error_code = _first_str(body.get("error_code"), body.get("code"))
        server_message = _first_str(body.get("message"))
        upgrade_url = _first_str(body.get("upgrade_url"))
        checkout_url, credit_pack_checkout_url = _extract_checkout_urls(body)

        billing_status = _get_header_str(
            getattr(response, "headers", None), BILLING_STATUS_HEADER
        )
        billing_action_url = _get_header_str(
            getattr(response, "headers", None), BILLING_ACTION_HEADER
        )

        raw_header = None
        response_headers = getattr(response, "headers", None)
        if response_headers is not None and hasattr(response_headers, "get"):
            raw_header = response_headers.get("Retry-After")
        retry_after = parse_retry_after(raw_header)

        parts = ["OilPriceAPI rate limit exceeded"]
        if error_code:
            parts[0] += f" ({error_code})"
        parts[0] += "."
        if server_message:
            parts.append(server_message)
        if retry_after is not None:
            parts.append(f"Retry after {int(retry_after)} seconds.")
        if checkout_url:
            parts.append(f"Checkout: {checkout_url}")
        if credit_pack_checkout_url:
            parts.append(f"Credit pack: {credit_pack_checkout_url}")
        if upgrade_url and upgrade_url != checkout_url:
            parts.append(f"Upgrade: {upgrade_url}")
        if billing_status:
            billing_part = f"Billing status: {billing_status}"
            if billing_action_url:
                billing_part += f" ({billing_action_url})"
            parts.append(billing_part)
        return cls(
            " ".join(parts),
            error_code=error_code,
            retry_after=retry_after,
            retry_after_header_present=isinstance(raw_header, str),
            upgrade_url=upgrade_url,
            checkout_url=checkout_url,
            credit_pack_checkout_url=credit_pack_checkout_url,
            billing_status=billing_status,
            billing_action_url=billing_action_url,
        )


# 429 error codes that mean the account's allowance is used up. Retrying cannot
# succeed until the quota resets or the plan changes.
DURABLE_QUOTA_ERROR_CODES = frozenset(
    {
        "MONTHLY_QUOTA_EXCEEDED",
        "TRIAL_EXPIRED",
        "TRIAL_LIMIT_EXCEEDED",
        "EMAIL_CONFIRMATION_REQUIRED",
        "PAYMENT_REQUIRED",
        "RATE_LIMIT_EXCEEDED",
    }
)
MAX_ATTEMPTS = 3
# Longest server-requested wait the provider will sit through before raising.
MAX_RETRY_WAIT_SECONDS = 10.0


def parse_retry_after(value: Any, now: datetime | None = None) -> float | None:
    """Parse a Retry-After header (delta-seconds or HTTP-date) into seconds."""
    if not isinstance(value, str) or not value.strip():
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if when is None or when.tzinfo is None:
        return None
    current = now or datetime.now(timezone.utc)
    return max((when - current).total_seconds(), 0.0)


class EntitlementError(OilPriceAPIError):
    """Raised when the account cannot access the requested dataset (HTTP 402/403)."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        error_code: str | None = None,
        checkout_url: str | None = None,
        credit_pack_checkout_url: str | None = None,
        upgrade_url: str | None = None,
        billing_status: str | None = None,
        billing_action_url: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.checkout_url = checkout_url
        self.credit_pack_checkout_url = credit_pack_checkout_url
        self.upgrade_url = upgrade_url
        self.billing_status = billing_status
        self.billing_action_url = billing_action_url

    @classmethod
    def from_response(cls, response: Any) -> "EntitlementError":
        """Build an EntitlementError from a 402/403 response body and headers."""
        status_code = getattr(response, "status_code", None)
        try:
            body = response.json()
        except Exception:  # noqa: BLE001
            body = None
        if not isinstance(body, dict):
            body = {}

        error_code = _first_str(body.get("error_code"), body.get("code"))
        server_message = _first_str(body.get("message"), body.get("error"))
        upgrade_url = _first_str(body.get("upgrade_url"), body.get("access_url"))
        checkout_url, credit_pack_checkout_url = _extract_checkout_urls(body)

        headers = getattr(response, "headers", None)
        billing_warning = body.get("billing_warning")
        billing_status = _first_str(
            _get_header_str(headers, BILLING_STATUS_HEADER),
            billing_warning.get("status")
            if isinstance(billing_warning, dict)
            else None,
        )
        billing_action_url = _first_str(
            _get_header_str(headers, BILLING_ACTION_HEADER),
            billing_warning.get("action_url")
            if isinstance(billing_warning, dict)
            else None,
        )

        lead = (
            "Payment required to access the requested OilPriceAPI dataset"
            if status_code == 402
            else "This account cannot access the requested dataset"
        )
        if error_code:
            lead += f" ({error_code})"
        parts = [f"{lead}."]

        if server_message:
            parts.append(server_message)
        if checkout_url:
            parts.append(f"Checkout: {checkout_url}")
        if credit_pack_checkout_url:
            parts.append(f"Credit pack: {credit_pack_checkout_url}")
        if upgrade_url and upgrade_url != checkout_url:
            parts.append(f"Upgrade: {upgrade_url}")
        if not any((checkout_url, credit_pack_checkout_url, upgrade_url)):
            parts.append("Review https://www.oilpriceapi.com/pricing")
        if billing_status:
            billing_part = f"Billing status: {billing_status}"
            if billing_action_url:
                billing_part += f" ({billing_action_url})"
            parts.append(billing_part)

        return cls(
            " ".join(parts),
            status_code=status_code if isinstance(status_code, int) else None,
            error_code=error_code,
            checkout_url=checkout_url,
            credit_pack_checkout_url=credit_pack_checkout_url,
            upgrade_url=upgrade_url,
            billing_status=billing_status,
            billing_action_url=billing_action_url,
        )


class ProviderTimeoutError(OilPriceAPIError):
    """Raised when OilPriceAPI does not respond within the provider timeout."""

    pass


class ResponseSchemaError(OilPriceAPIError):
    """Raised when a successful response has no usable source data."""

    pass


class NotFoundError(OilPriceAPIError):
    """Raised when commodity is not found."""

    pass


class OilPriceAPIQueryParams(QueryParams):
    """OilPriceAPI Query Parameters.

    Source: https://docs.oilpriceapi.com
    """

    __json_schema_extra__ = {
        "symbol": {
            "multiple_items_allowed": False,
            "choices": AVAILABLE_SYMBOLS,
        }
    }

    symbol: str | None = Field(
        default=None,
        description="The commodity symbol to fetch. If None, returns the API default latest record. "
        f"Available symbols: {', '.join(AVAILABLE_SYMBOLS)}",
    )
    as_of: str | None = Field(
        default=None,
        description="Optional point-in-time vintage timestamp (ISO-8601 date or UTC datetime).",
    )

    @field_validator("symbol", mode="before")
    @classmethod
    def validate_symbol(cls, v: str | None) -> str | None:
        """Validate that symbol is in the list of available symbols."""
        if v is None:
            return v
        v_upper = v.upper()
        if v_upper not in AVAILABLE_SYMBOLS:
            raise ValueError(
                f"Invalid symbol '{v}'. Available symbols: {', '.join(AVAILABLE_SYMBOLS)}"
            )
        return v_upper

    @field_validator("as_of", mode="before")
    @classmethod
    def validate_as_of(cls, v: Any) -> str | None:
        """Validate and normalize ISO-8601 point-in-time vintage."""
        return normalize_as_of(v)


class OilPriceAPIData(Data):
    """OilPriceAPI Oil Price Data Model."""

    symbol: str = Field(description="The commodity symbol/code.")
    name: str = Field(description="The commodity name.")
    price: float = Field(description="The current price.")
    currency: str = Field(description="The price currency (e.g., USD).")
    unit: str = Field(description="The unit of measurement (e.g., barrel, therm).")
    updated_at: datetime = Field(description="The timestamp of the last price update.")
    source: str | None = Field(
        default=None, description="The API-provided source label, when available."
    )
    change: float | None = Field(default=None, description="The absolute price change.")
    change_percent: float | None = Field(
        default=None, description="The percentage price change."
    )
    as_of: str | None = Field(
        default=None,
        description="Point-in-time vintage timestamp reported by the API, when available.",
    )
    signature_receipt: SignatureReceipt | None = Field(
        default=None,
        description="Ed25519 cryptographic attestation receipt metadata, when present in response headers.",
    )


class OilPriceAPIFetcher(Fetcher[OilPriceAPIQueryParams, list[OilPriceAPIData]]):
    """OilPriceAPI Oil Price Fetcher."""

    require_credentials = True

    @staticmethod
    def transform_query(params: dict[str, Any]) -> OilPriceAPIQueryParams:
        """Transform the query parameters."""
        return OilPriceAPIQueryParams(**params)

    @staticmethod
    async def _fetch_with_retry_metadata(
        client: httpx.AsyncClient,
        url: str,
        headers: dict[str, str],
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ) -> tuple[dict[str, Any], SignatureReceipt | None]:
        """Fetch JSON payload + signature receipt, retrying only short-lived 429s."""
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                return await OilPriceAPIFetcher._fetch_once_with_metadata(
                    client, url, headers
                )
            except RateLimitError as exc:
                if exc.durable or attempt == MAX_ATTEMPTS:
                    raise
                if exc.retry_after is not None:
                    delay = exc.retry_after
                elif exc.retry_after_header_present:
                    # Unparseable Retry-After: we cannot honor it, so do not
                    # guess and retry early.
                    raise
                else:
                    delay = float(2 ** (attempt - 1))
                if delay > MAX_RETRY_WAIT_SECONDS:
                    raise
                await sleep(delay)
        raise AssertionError("unreachable")  # pragma: no cover

    @staticmethod
    async def _fetch_with_retry(
        client: httpx.AsyncClient,
        url: str,
        headers: dict[str, str],
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ) -> dict[str, Any]:
        """Fetch data, retrying only short-lived 429s within the wait budget."""
        data, _ = await OilPriceAPIFetcher._fetch_with_retry_metadata(
            client, url, headers, sleep=sleep
        )
        return data

    @staticmethod
    async def _fetch_once_with_metadata(
        client: httpx.AsyncClient,
        url: str,
        headers: dict[str, str],
    ) -> tuple[dict[str, Any], SignatureReceipt | None]:
        """Perform one request, surface billing warnings, and extract receipt metadata."""
        try:
            response = await client.get(url, headers=headers)
        except httpx.TimeoutException as exc:
            raise ProviderTimeoutError(
                "OilPriceAPI request timed out. Retry later or reduce the requested scope."
            ) from exc

        emit_billing_warning(response)

        if response.status_code == 401:
            raise AuthenticationError(
                "Invalid API key. Check your OilPriceAPI credentials."
            )
        if response.status_code == 429:
            raise RateLimitError.from_response(response)
        if response.status_code in (402, 403):
            raise EntitlementError.from_response(response)
        if response.status_code == 404:
            raise NotFoundError("Commodity not found.")

        response.raise_for_status()
        try:
            data = response.json()
        except (TypeError, ValueError) as exc:
            raise ResponseSchemaError(
                "OilPriceAPI returned malformed JSON for a successful request."
            ) from exc
        if not isinstance(data, dict):
            raise ResponseSchemaError(
                "OilPriceAPI returned a non-object response for a successful request."
            )
        receipt = extract_signature_receipt(response)
        return data, receipt

    @staticmethod
    async def _fetch_once(
        client: httpx.AsyncClient,
        url: str,
        headers: dict[str, str],
    ) -> dict[str, Any]:
        """Perform one request and map error statuses to typed errors."""
        data, _ = await OilPriceAPIFetcher._fetch_once_with_metadata(
            client, url, headers
        )
        return data

    @staticmethod
    async def aextract_data(
        query: OilPriceAPIQueryParams,
        credentials: dict[str, str] | None,
        **kwargs: Any,
    ) -> list[dict[str, Any]]:
        """Extract data from OilPriceAPI."""
        api_key = credentials.get("api_key") if credentials else None
        if not api_key:
            raise AuthenticationError(
                "OilPriceAPI API key is required. "
                "Create or manage a key at https://www.oilpriceapi.com/auth/signup"
            )

        headers = build_request_headers(api_key)

        params: dict[str, str] = {}
        if query.symbol:
            params["by_code"] = SYMBOL_MAPPING.get(query.symbol, query.symbol)
        if query.as_of:
            params["as_of"] = query.as_of

        url = f"{OILPRICEAPI_BASE_URL}/prices/latest"
        if params:
            url = f"{url}?{urlencode(params)}"

        async with httpx.AsyncClient(timeout=30.0) as client:
            data, receipt = await OilPriceAPIFetcher._fetch_with_retry_metadata(
                client, url, headers
            )

            payload = data.get("data")
            records: Any = None
            if isinstance(payload, dict):
                if "prices" in payload:
                    records = payload["prices"]
                elif isinstance(payload.get("price"), dict):
                    records = [payload["price"]]
                elif "code" in payload or "price" in payload:
                    records = [payload]
            elif isinstance(payload, list):
                records = payload

            if (
                not isinstance(records, list)
                or not records
                or not all(isinstance(record, dict) for record in records)
            ):
                raise ResponseSchemaError(
                    "OilPriceAPI returned no usable price in a successful response."
                )
            return attach_signature_receipt(records, receipt)

    @staticmethod
    def transform_data(
        query: OilPriceAPIQueryParams,
        data: list[dict[str, Any]],
        **kwargs: Any,
    ) -> list[OilPriceAPIData]:
        """Transform API response to OilPriceAPIData models."""
        if not data:
            raise ResponseSchemaError("OilPriceAPI returned no price records.")

        results = []

        for item in data:
            if not isinstance(item, dict):
                raise ResponseSchemaError(
                    "OilPriceAPI returned a non-object price record."
                )

            raw_symbol = item.get("code") or item.get("symbol")
            if not isinstance(raw_symbol, str) or not raw_symbol.strip():
                raise ResponseSchemaError(
                    "OilPriceAPI price record is missing its code."
                )

            try:
                price = float(item["price"])
            except (KeyError, TypeError, ValueError) as exc:
                raise ResponseSchemaError(
                    f"OilPriceAPI price record {raw_symbol} has no numeric price."
                ) from exc
            if not isfinite(price):
                raise ResponseSchemaError(
                    f"OilPriceAPI price record {raw_symbol} has a non-finite price."
                )

            currency = item.get("currency")
            unit_value = item.get("unit")
            if not isinstance(currency, str) or not currency.strip():
                raise ResponseSchemaError(
                    f"OilPriceAPI price record {raw_symbol} is missing currency."
                )
            if not isinstance(unit_value, str) or not unit_value.strip():
                raise ResponseSchemaError(
                    f"OilPriceAPI price record {raw_symbol} is missing unit."
                )

            updated_at_str = item.get("created_at") or item.get("updated_at")
            if isinstance(updated_at_str, datetime):
                updated_at = updated_at_str
            elif isinstance(updated_at_str, str) and updated_at_str.strip():
                try:
                    updated_at = datetime.fromisoformat(
                        updated_at_str.replace("Z", "+00:00")
                    )
                except ValueError as exc:
                    raise ResponseSchemaError(
                        f"OilPriceAPI price record {raw_symbol} has a malformed timestamp."
                    ) from exc
            else:
                raise ResponseSchemaError(
                    f"OilPriceAPI price record {raw_symbol} is missing its timestamp."
                )

            # Get the symbol - use OpenBB symbol if available
            symbol = REVERSE_SYMBOL_MAPPING.get(raw_symbol, raw_symbol)

            # Clean up unit string
            unit = unit_value.removeprefix("per ").strip()
            if not unit:
                raise ResponseSchemaError(
                    f"OilPriceAPI price record {raw_symbol} has an empty unit."
                )

            as_of_val = item.get("as_of")
            results.append(
                OilPriceAPIData(
                    symbol=symbol,
                    name=item.get("name") or raw_symbol,
                    price=price,
                    currency=currency,
                    unit=unit,
                    updated_at=updated_at,
                    source=(
                        item.get("source")
                        if isinstance(item.get("source"), str)
                        else None
                    ),
                    change=item.get("change"),
                    change_percent=item.get("change_percent"),
                    as_of=(
                        as_of_val
                        if isinstance(as_of_val, str) and as_of_val.strip()
                        else query.as_of
                    ),
                    signature_receipt=parse_signature_receipt(item),
                )
            )

        return results
