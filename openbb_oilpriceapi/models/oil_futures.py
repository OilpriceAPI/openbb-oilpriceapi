"""OilPriceAPI Futures model and fetcher."""

from datetime import date as date_type, datetime
from math import isfinite
from typing import Any, Literal
from urllib.parse import urlencode

import httpx
from openbb_core.provider.abstract.data import Data
from openbb_core.provider.abstract.fetcher import Fetcher
from openbb_core.provider.abstract.query_params import QueryParams
from pydantic import Field, field_validator, model_validator
from openbb_oilpriceapi.models.oil_price import (
    AuthenticationError,
    OilPriceAPIFetcher,
    ResponseSchemaError,
    attach_signature_receipt,
    normalize_as_of,
    parse_signature_receipt,
)
from openbb_oilpriceapi.utils.attestation import SignatureReceipt
from openbb_oilpriceapi.utils.constants import (
    AVAILABLE_FUTURES_SYMBOLS,
    FUTURES_CONTRACT_MAPPING,
    OILPRICEAPI_BASE_URL,
    REVERSE_FUTURES_CONTRACT_MAPPING,
    SETTLEMENT_CURVE_SYMBOLS,
)
from openbb_oilpriceapi.utils.telemetry import build_request_headers

FUTURES_VIEWS = ["latest", "curve"]


def _parse_optional_datetime(
    value: Any, field_name: str, contract: str
) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ResponseSchemaError(
                f"OilPriceAPI futures contract {contract} has a malformed {field_name}."
            ) from exc
    raise ResponseSchemaError(
        f"OilPriceAPI futures contract {contract} has a malformed {field_name}."
    )


def _optional_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if isfinite(parsed) else None


class OilFuturesQueryParams(QueryParams):
    """OilPriceAPI Futures Query Parameters.

    Source: https://docs.oilpriceapi.com
    """

    __json_schema_extra__ = {
        "symbol": {
            "multiple_items_allowed": False,
            "choices": AVAILABLE_FUTURES_SYMBOLS,
        },
        "view": {
            "multiple_items_allowed": False,
            "choices": FUTURES_VIEWS,
        },
    }

    symbol: str = Field(
        default="BRENT",
        description="The futures contract family to fetch. "
        f"Available symbols: {', '.join(AVAILABLE_FUTURES_SYMBOLS)}. "
        "NBP (UK gas, pence per therm) and IRISH_POWER (EUR per MWh, thinly "
        "traded, so a settlement may be an exchange estimate) are daily "
        "settlement curves; NBP quarters, seasons and years are averages "
        "derived from the months.",
    )
    view: Literal["latest", "curve"] = Field(
        default="latest",
        description="Whether to request latest contracts ('latest') or forward curve analysis ('curve').",
    )
    date: str | None = Field(
        default=None,
        description="Optional ISO-8601 base date (YYYY-MM-DD) for forward curve queries, "
        "or the trading date for NBP and IRISH_POWER.",
    )
    as_of: str | None = Field(
        default=None,
        description="Optional point-in-time vintage timestamp (ISO-8601 date or UTC datetime). "
        "Not available for NBP and IRISH_POWER; use date for those.",
    )

    @field_validator("symbol", mode="before")
    @classmethod
    def validate_symbol(cls, v: Any) -> str:
        """Validate futures symbol (OpenBB symbol or OilPriceAPI futures slug)."""
        if not isinstance(v, str) or not v.strip():
            raise ValueError(
                f"Invalid futures symbol '{v}'. Available symbols: {', '.join(AVAILABLE_FUTURES_SYMBOLS)}"
            )
        cleaned = v.strip()
        upper = cleaned.upper()
        if upper in FUTURES_CONTRACT_MAPPING:
            return upper
        lower = cleaned.lower()
        if lower in REVERSE_FUTURES_CONTRACT_MAPPING:
            return REVERSE_FUTURES_CONTRACT_MAPPING[lower]
        raise ValueError(
            f"Invalid futures symbol '{v}'. Available symbols: {', '.join(AVAILABLE_FUTURES_SYMBOLS)}"
        )

    @field_validator("date", mode="before")
    @classmethod
    def validate_date(cls, v: Any) -> str | None:
        """Validate optional YYYY-MM-DD base date."""
        if v is None:
            return None
        if isinstance(v, datetime):
            return v.date().isoformat()
        if isinstance(v, date_type):
            return v.isoformat()
        if isinstance(v, str) and v.strip():
            cleaned = v.strip()
            try:
                return date_type.fromisoformat(cleaned).isoformat()
            except ValueError as exc:
                raise ValueError(f"Invalid date '{v}'. Expected YYYY-MM-DD.") from exc
        raise ValueError(f"Invalid date '{v}'. Expected YYYY-MM-DD.")

    @field_validator("as_of", mode="before")
    @classmethod
    def validate_as_of(cls, v: Any) -> str | None:
        """Validate and normalize ISO-8601 point-in-time vintage."""
        return normalize_as_of(v)

    @model_validator(mode="after")
    def reject_as_of_for_settlement_curves(self) -> "OilFuturesQueryParams":
        """These routes have no vintages, so as_of would return the latest curve."""
        if self.as_of and self.symbol in SETTLEMENT_CURVE_SYMBOLS:
            raise ValueError(
                f"as_of is not available for {self.symbol}; use date for a trading date."
            )
        return self


class OilFuturesData(Data):
    """OilPriceAPI Futures Contract Data Model."""

    symbol: str = Field(
        description="The OpenBB futures family symbol (e.g., BRENT, WTI)."
    )
    contract_code: str = Field(description="The exchange/OilPriceAPI contract code.")
    contract_month: str | None = Field(
        default=None, description="Delivery month label for the futures contract."
    )
    price: float = Field(description="Contract last or settlement price.")
    currency: str = Field(
        description="The price currency (e.g., USD, EUR, GBP). GBp is pence, not pounds."
    )
    unit: str | None = Field(
        default=None, description="Quote unit, when provided (e.g., pence per therm)."
    )
    period: str | None = Field(
        default=None,
        description="Delivery period (month, quarter, season, year), when provided.",
    )
    delivery_start: str | None = Field(
        default=None, description="First delivery day (YYYY-MM-DD), when provided."
    )
    delivery_end: str | None = Field(
        default=None, description="Last delivery day (YYYY-MM-DD), when provided."
    )
    derived: bool | None = Field(
        default=None,
        description="True for an average derived from monthly contracts.",
    )
    settlement: float | None = Field(
        default=None, description="Official settlement price, when provided."
    )
    settlement_date: str | None = Field(
        default=None, description="Exchange settlement/trading date (YYYY-MM-DD)."
    )
    open: float | None = Field(default=None, description="Session open price.")
    high: float | None = Field(default=None, description="Session high price.")
    low: float | None = Field(default=None, description="Session low price.")
    close: float | None = Field(default=None, description="Session close price.")
    volume: float | None = Field(default=None, description="Reported contract volume.")
    change: float | None = Field(default=None, description="Absolute price change.")
    change_percent: float | None = Field(
        default=None, description="Percentage price change."
    )
    updated_at: datetime | None = Field(
        default=None, description="Last update timestamp."
    )
    collected_at: datetime | None = Field(
        default=None, description="Timestamp when OilPriceAPI collected the record."
    )
    source_observed_at: datetime | None = Field(
        default=None, description="Exchange/source observation timestamp."
    )
    source: str | None = Field(
        default=None, description="Exchange or API-provided source label."
    )
    signature_receipt: SignatureReceipt | None = Field(
        default=None,
        description="Ed25519 cryptographic attestation receipt metadata, when present in response headers.",
    )


class OilFuturesFetcher(Fetcher[OilFuturesQueryParams, list[OilFuturesData]]):
    """OilPriceAPI Futures Fetcher."""

    require_credentials = True

    @staticmethod
    def transform_query(params: dict[str, Any]) -> OilFuturesQueryParams:
        """Transform the query parameters."""
        return OilFuturesQueryParams(**params)

    @staticmethod
    async def aextract_data(
        query: OilFuturesQueryParams,
        credentials: dict[str, str] | None,
        **kwargs: Any,
    ) -> list[dict[str, Any]]:
        """Extract futures contracts or forward curve data from OilPriceAPI."""
        api_key = credentials.get("api_key") if credentials else None
        if not api_key:
            raise AuthenticationError(
                "OilPriceAPI API key is required. "
                "Create or manage a key at https://www.oilpriceapi.com/auth/signup"
            )

        headers = build_request_headers(api_key)
        slug = FUTURES_CONTRACT_MAPPING[query.symbol]
        path = f"/futures/{slug}"
        if query.view == "curve" and query.symbol not in SETTLEMENT_CURVE_SYMBOLS:
            path = f"{path}/curve"

        params: dict[str, str] = {}
        if query.date:
            params["date"] = query.date
        if query.as_of:
            params["as_of"] = query.as_of

        url = f"{OILPRICEAPI_BASE_URL}{path}"
        if params:
            url = f"{url}?{urlencode(params)}"

        async with httpx.AsyncClient(timeout=30.0) as client:
            data, receipt = await OilPriceAPIFetcher._fetch_with_retry_metadata(
                client, url, headers
            )

        container = data.get("data") if isinstance(data.get("data"), dict) else data
        top_source = (
            container.get("source")
            if isinstance(container.get("source"), str)
            else data.get("source")
            if isinstance(data.get("source"), str)
            else None
        )
        top_currency = (
            container.get("currency")
            if isinstance(container.get("currency"), str)
            else data.get("currency")
            if isinstance(data.get("currency"), str)
            else None
        )

        raw_records: Any = None
        for key in ("contracts", "curve", "prices"):
            candidate = container.get(key)
            if isinstance(candidate, list):
                raw_records = candidate
                break

        if (
            not isinstance(raw_records, list)
            or not raw_records
            or not all(isinstance(record, dict) for record in raw_records)
        ):
            raise ResponseSchemaError(
                "OilPriceAPI returned no usable futures contracts in a successful response."
            )

        enriched = []
        for record in raw_records:
            merged = dict(record)
            if top_source and not merged.get("source"):
                merged["source"] = top_source
            if top_currency and not merged.get("currency"):
                merged["currency"] = top_currency
            if query.symbol in SETTLEMENT_CURVE_SYMBOLS:
                merged["unit"] = container.get("unit")
                merged["settlement_date"] = container.get("trade_date")
            enriched.append(merged)

        return attach_signature_receipt(enriched, receipt)

    @staticmethod
    def transform_data(
        query: OilFuturesQueryParams,
        data: list[dict[str, Any]],
        **kwargs: Any,
    ) -> list[OilFuturesData]:
        """Transform API response to OilFuturesData models."""
        if not data:
            raise ResponseSchemaError("OilPriceAPI returned no futures records.")

        results: list[OilFuturesData] = []
        for item in data:
            if not isinstance(item, dict):
                raise ResponseSchemaError(
                    "OilPriceAPI returned a non-object futures contract."
                )

            contract_code = (
                item.get("code") or item.get("contract_code") or item.get("contract")
            )
            if not isinstance(contract_code, str) or not contract_code.strip():
                raise ResponseSchemaError(
                    "OilPriceAPI futures contract is missing its contract code."
                )

            raw_price = next(
                (
                    item[key]
                    for key in ("last_price", "price", "settlement", "close")
                    if key in item and item[key] is not None
                ),
                None,
            )
            price = _optional_float(raw_price)
            if price is None:
                raise ResponseSchemaError(
                    f"OilPriceAPI futures contract {contract_code} has no numeric price."
                )

            currency = item.get("currency")
            if not isinstance(currency, str) or not currency.strip():
                raise ResponseSchemaError(
                    f"OilPriceAPI futures contract {contract_code} is missing currency."
                )

            results.append(
                OilFuturesData(
                    symbol=query.symbol,
                    contract_code=contract_code.strip(),
                    contract_month=(
                        str(item["contract_month"]).strip()
                        if item.get("contract_month") is not None
                        else None
                    ),
                    price=price,
                    currency=currency.strip(),
                    unit=item.get("unit"),
                    period=item.get("period"),
                    delivery_start=item.get("delivery_start"),
                    delivery_end=item.get("delivery_end"),
                    derived=item.get("derived"),
                    settlement=_optional_float(item.get("settlement")),
                    settlement_date=(
                        item["settlement_date"].strip()
                        if isinstance(item.get("settlement_date"), str)
                        and item["settlement_date"].strip()
                        else None
                    ),
                    open=_optional_float(item.get("open")),
                    high=_optional_float(item.get("high")),
                    low=_optional_float(item.get("low")),
                    close=_optional_float(item.get("close")),
                    volume=_optional_float(item.get("volume")),
                    change=_optional_float(item.get("change")),
                    change_percent=_optional_float(item.get("change_percent")),
                    updated_at=_parse_optional_datetime(
                        item.get("updated_at") or item.get("created_at"),
                        "updated_at",
                        contract_code,
                    ),
                    collected_at=_parse_optional_datetime(
                        item.get("collected_at"), "collected_at", contract_code
                    ),
                    source_observed_at=_parse_optional_datetime(
                        item.get("source_observed_at") or item.get("observed_at"),
                        "source_observed_at",
                        contract_code,
                    ),
                    source=(
                        item["source"].strip()
                        if isinstance(item.get("source"), str)
                        and item["source"].strip()
                        else None
                    ),
                    signature_receipt=parse_signature_receipt(item),
                )
            )

        return results
