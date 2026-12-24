"""OilPriceAPI Drilling Intelligence model and fetcher."""

from datetime import datetime
from math import isfinite
import re
from typing import Any, Literal
from urllib.parse import urlencode

import httpx
from openbb_core.provider.abstract.data import Data
from openbb_core.provider.abstract.fetcher import Fetcher
from openbb_core.provider.abstract.query_params import QueryParams
from pydantic import Field, field_validator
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
    AVAILABLE_DRILLING_DATASETS,
    DRILLING_DATASET_PATHS,
    OILPRICEAPI_BASE_URL,
)
from openbb_oilpriceapi.utils.telemetry import build_request_headers

_STATE_RE = re.compile(r"^[A-Z]{2}$")


def _optional_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if isfinite(parsed) else None


def _parse_optional_datetime(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ResponseSchemaError(
                "OilPriceAPI drilling record has a malformed timestamp."
            ) from exc
    raise ResponseSchemaError("OilPriceAPI drilling record has a malformed timestamp.")


class OilDrillingQueryParams(QueryParams):
    """OilPriceAPI Drilling Intelligence Query Parameters.

    Source: https://docs.oilpriceapi.com
    """

    __json_schema_extra__ = {
        "dataset": {
            "multiple_items_allowed": False,
            "choices": AVAILABLE_DRILLING_DATASETS,
        }
    }

    dataset: Literal[
        "summary",
        "frac_spreads",
        "duc_wells",
        "completions",
        "wells_drilled",
        "well_permits",
    ] = Field(
        default="summary",
        description="Drilling intelligence dataset to fetch from /v1/drilling-intelligence.",
    )
    period: str | None = Field(
        default=None,
        description="Optional period filter (supported on frac_spreads and duc_wells).",
    )
    state_code: str | None = Field(
        default=None,
        description="Optional two-letter US state code filter (supported on well_permits).",
    )
    days: int | None = Field(
        default=None,
        ge=1,
        description="Optional lookback window in days (supported on well_permits).",
    )
    per_page: int | None = Field(
        default=None,
        ge=1,
        description="Optional page size (supported on well_permits).",
    )
    page: int | None = Field(
        default=None,
        ge=1,
        description="Optional page number (supported on well_permits).",
    )
    as_of: str | None = Field(
        default=None,
        description="Optional point-in-time vintage timestamp (ISO-8601 date or UTC datetime).",
    )

    @field_validator("state_code", mode="before")
    @classmethod
    def validate_state_code(cls, v: Any) -> str | None:
        if v is None:
            return None
        if not isinstance(v, str) or not _STATE_RE.match(v.strip().upper()):
            raise ValueError(
                f"Invalid state_code '{v}'. Expected a two-letter US state code such as TX."
            )
        return v.strip().upper()

    @field_validator("as_of", mode="before")
    @classmethod
    def validate_as_of(cls, v: Any) -> str | None:
        return normalize_as_of(v)


class OilDrillingData(Data):
    """OilPriceAPI Drilling Intelligence Data Model."""

    dataset: str = Field(description="Drilling intelligence dataset name.")
    code: str | None = Field(
        default=None, description="Metric or OilPriceAPI series code."
    )
    name: str | None = Field(default=None, description="Human-readable metric name.")
    basin: str | None = Field(default=None, description="Basin or region name.")
    state: str | None = Field(
        default=None, description="Two-letter US state code, when applicable."
    )
    value: float | None = Field(default=None, description="Numeric metric value.")
    unit: str | None = Field(default=None, description="Unit of measurement.")
    period: str | None = Field(
        default=None, description="Reporting period or date label."
    )
    permit_date: str | None = Field(
        default=None, description="Well permit date (for well_permits)."
    )
    operator: str | None = Field(
        default=None, description="Operator name (for well_permits)."
    )
    well_name: str | None = Field(
        default=None, description="Well name (for well_permits)."
    )
    api_number: str | None = Field(
        default=None, description="Well API number (for well_permits)."
    )
    updated_at: datetime | None = Field(
        default=None, description="Timestamp of the latest data point."
    )
    source: str | None = Field(
        default=None, description="API-provided source label, when available."
    )
    signature_receipt: SignatureReceipt | None = Field(
        default=None,
        description="Ed25519 cryptographic attestation receipt metadata, when present in response headers.",
    )


class OilDrillingFetcher(Fetcher[OilDrillingQueryParams, list[OilDrillingData]]):
    """OilPriceAPI Drilling Intelligence Fetcher."""

    require_credentials = True

    @staticmethod
    def transform_query(params: dict[str, Any]) -> OilDrillingQueryParams:
        """Transform the query parameters."""
        return OilDrillingQueryParams(**params)

    @staticmethod
    async def aextract_data(
        query: OilDrillingQueryParams,
        credentials: dict[str, str] | None,
        **kwargs: Any,
    ) -> list[dict[str, Any]]:
        """Extract drilling intelligence records from OilPriceAPI."""
        api_key = credentials.get("api_key") if credentials else None
        if not api_key:
            raise AuthenticationError(
                "OilPriceAPI API key is required. "
                "Create or manage a key at https://www.oilpriceapi.com/auth/signup"
            )

        headers = build_request_headers(api_key)
        endpoint_suffix = DRILLING_DATASET_PATHS[query.dataset]
        params: dict[str, str] = {}
        if query.period:
            params["period"] = query.period
        if query.state_code:
            params["state_code"] = query.state_code
        if query.days is not None:
            params["days"] = str(query.days)
        if query.per_page is not None:
            params["per_page"] = str(query.per_page)
        if query.page is not None:
            params["page"] = str(query.page)
        if query.as_of:
            params["as_of"] = query.as_of

        url = f"{OILPRICEAPI_BASE_URL}/drilling-intelligence/{endpoint_suffix}"
        if params:
            url = f"{url}?{urlencode(params)}"

        async with httpx.AsyncClient(timeout=30.0) as client:
            data, receipt = await OilPriceAPIFetcher._fetch_with_retry_metadata(
                client, url, headers
            )

        payload = data.get("data") if isinstance(data.get("data"), dict) else data
        records: list[dict[str, Any]] | None = None

        candidate_keys = (
            query.dataset,
            "permits",
            "well_permits",
            "frac_spreads",
            "duc_wells",
            "completions",
            "wells_drilled",
            "history",
            "metrics",
            "records",
            "items",
        )
        for key in candidate_keys:
            candidate = payload.get(key)
            if isinstance(candidate, list) and candidate:
                if all(isinstance(item, dict) for item in candidate):
                    records = candidate
                    break

        if (
            records is None
            and query.dataset == "summary"
            and isinstance(payload, dict)
            and payload
        ):
            # Summary endpoints may return scalar headline metrics keyed by metric name.
            summary_rows: list[dict[str, Any]] = []
            updated_at = payload.get("last_updated") or payload.get("updated_at")
            source = payload.get("source")
            for key, val in payload.items():
                if (
                    isinstance(val, (int, float))
                    and not isinstance(val, bool)
                    and isfinite(float(val))
                ):
                    row: dict[str, Any] = {
                        "code": key,
                        "name": key,
                        "value": float(val),
                    }
                    if updated_at:
                        row["updated_at"] = updated_at
                    if isinstance(source, str):
                        row["source"] = source
                    summary_rows.append(row)
                elif isinstance(val, dict) and any(
                    isinstance(val.get(num_key), (int, float))
                    and not isinstance(val.get(num_key), bool)
                    for num_key in ("value", "count", "national_count", "price")
                ):
                    row = dict(val)
                    row.setdefault("code", key)
                    row.setdefault("name", key)
                    if updated_at and not row.get("updated_at"):
                        row["updated_at"] = updated_at
                    summary_rows.append(row)
            if summary_rows:
                records = summary_rows

        if not records:
            raise ResponseSchemaError(
                "OilPriceAPI returned no usable drilling intelligence records in a successful response."
            )

        return attach_signature_receipt(records, receipt)

    @staticmethod
    def transform_data(
        query: OilDrillingQueryParams,
        data: list[dict[str, Any]],
        **kwargs: Any,
    ) -> list[OilDrillingData]:
        """Transform API response to OilDrillingData models."""
        if not data:
            raise ResponseSchemaError(
                "OilPriceAPI returned no drilling intelligence records."
            )

        results: list[OilDrillingData] = []
        for item in data:
            if not isinstance(item, dict):
                raise ResponseSchemaError(
                    "OilPriceAPI returned a non-object drilling intelligence record."
                )

            raw_value = next(
                (
                    item[k]
                    for k in ("value", "count", "national_count", "price")
                    if k in item and item[k] is not None
                ),
                None,
            )
            value = _optional_float(raw_value)
            code = item.get("code")
            name = item.get("name")
            basin = item.get("basin") or item.get("region")
            state = item.get("state") or item.get("state_code")
            api_number = item.get("api_number")
            permit_date = item.get("permit_date")

            if (
                value is None
                and not isinstance(code, str)
                and not isinstance(api_number, str)
                and not isinstance(permit_date, str)
            ):
                raise ResponseSchemaError(
                    "OilPriceAPI drilling record is missing both metric value and identifier fields."
                )

            results.append(
                OilDrillingData(
                    dataset=query.dataset,
                    code=code.strip()
                    if isinstance(code, str) and code.strip()
                    else None,
                    name=name.strip()
                    if isinstance(name, str) and name.strip()
                    else None,
                    basin=basin.strip()
                    if isinstance(basin, str) and basin.strip()
                    else None,
                    state=state.strip()
                    if isinstance(state, str) and state.strip()
                    else None,
                    value=value,
                    unit=(
                        item["unit"].strip()
                        if isinstance(item.get("unit"), str) and item["unit"].strip()
                        else None
                    ),
                    period=(
                        item["period"].strip()
                        if isinstance(item.get("period"), str)
                        and item["period"].strip()
                        else item["source_date"].strip()
                        if isinstance(item.get("source_date"), str)
                        and item["source_date"].strip()
                        else None
                    ),
                    permit_date=(
                        permit_date.strip()
                        if isinstance(permit_date, str) and permit_date.strip()
                        else None
                    ),
                    operator=(
                        item["operator"].strip()
                        if isinstance(item.get("operator"), str)
                        and item["operator"].strip()
                        else item["operator_name"].strip()
                        if isinstance(item.get("operator_name"), str)
                        and item["operator_name"].strip()
                        else None
                    ),
                    well_name=(
                        item["well_name"].strip()
                        if isinstance(item.get("well_name"), str)
                        and item["well_name"].strip()
                        else None
                    ),
                    api_number=(
                        api_number.strip()
                        if isinstance(api_number, str) and api_number.strip()
                        else None
                    ),
                    updated_at=_parse_optional_datetime(
                        item.get("updated_at")
                        or item.get("created_at")
                        or item.get("last_updated")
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
