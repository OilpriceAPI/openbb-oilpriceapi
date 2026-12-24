"""OilPriceAPI Well Production model and fetcher."""

from datetime import date as date_type, datetime
from math import isfinite
import re
from typing import Any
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
from openbb_oilpriceapi.utils.constants import OILPRICEAPI_BASE_URL
from openbb_oilpriceapi.utils.telemetry import build_request_headers

_PERIOD_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_STATE_RE = re.compile(r"^[A-Z]{2}$")


def _optional_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if isfinite(parsed) else None


def _optional_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _normalize_iso_date(value: Any, field_name: str) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date_type):
        return value.isoformat()
    if isinstance(value, str) and value.strip():
        try:
            return date_type.fromisoformat(value.strip()).isoformat()
        except ValueError as exc:
            raise ValueError(
                f"Invalid {field_name} '{value}'. Expected YYYY-MM-DD."
            ) from exc
    raise ValueError(f"Invalid {field_name} '{value}'. Expected YYYY-MM-DD.")


class OilWellProductionQueryParams(QueryParams):
    """OilPriceAPI Well Production Query Parameters.

    Supports state-level production snapshots (`/v1/well-production/states`),
    state production history (`/v1/well-production/states/{state_code}`),
    and per-well history (`/v1/well-production/wells/{api_number}`).
    """

    state_code: str | None = Field(
        default=None,
        description="Two-letter US state code (e.g., TX, ND, NM) for state production history.",
    )
    api_number: str | None = Field(
        default=None,
        description="14-digit US well API number for well-level production history.",
    )
    period: str | None = Field(
        default=None,
        description="Optional month filter (YYYY-MM) when requesting state summaries.",
    )
    start_date: str | None = Field(
        default=None,
        description="Optional start date (YYYY-MM-DD) for state history queries.",
    )
    end_date: str | None = Field(
        default=None,
        description="Optional end date (YYYY-MM-DD) for state history queries.",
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

    @field_validator("api_number", mode="before")
    @classmethod
    def validate_api_number(cls, v: Any) -> str | None:
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError("api_number must be a 14-digit string.")
        digits = re.sub(r"[^0-9]", "", v)
        if len(digits) != 14:
            raise ValueError(
                f"Invalid api_number '{v}'. Well API number must contain 14 digits."
            )
        return digits

    @field_validator("period", mode="before")
    @classmethod
    def validate_period(cls, v: Any) -> str | None:
        if v is None:
            return None
        if not isinstance(v, str) or not _PERIOD_RE.match(v.strip()):
            raise ValueError(f"Invalid period '{v}'. Expected YYYY-MM.")
        return v.strip()

    @field_validator("start_date", mode="before")
    @classmethod
    def validate_start_date(cls, v: Any) -> str | None:
        return _normalize_iso_date(v, "start_date")

    @field_validator("end_date", mode="before")
    @classmethod
    def validate_end_date(cls, v: Any) -> str | None:
        return _normalize_iso_date(v, "end_date")

    @field_validator("as_of", mode="before")
    @classmethod
    def validate_as_of(cls, v: Any) -> str | None:
        return normalize_as_of(v)

    @model_validator(mode="after")
    def validate_scope(self) -> "OilWellProductionQueryParams":
        if self.state_code and self.api_number:
            raise ValueError("Specify either state_code or api_number, not both.")
        return self


class OilWellProductionData(Data):
    """OilPriceAPI Well Production Data Model."""

    period: str = Field(description="Production reporting month (YYYY-MM).")
    state: str | None = Field(
        default=None, description="Two-letter US state code, when available."
    )
    api_number: str | None = Field(
        default=None, description="14-digit well API number for well-level records."
    )
    well_name: str | None = Field(
        default=None, description="Well name for well-level records."
    )
    operator: str | None = Field(
        default=None, description="Operator name for well-level records."
    )
    oil_bbl: float | None = Field(
        default=None, description="Oil production in barrels."
    )
    oil_bpd: float | None = Field(
        default=None, description="Oil production in barrels per day."
    )
    gas_mcf: float | None = Field(
        default=None, description="Natural gas production in Mcf."
    )
    water_bbl: float | None = Field(
        default=None, description="Water production in barrels."
    )
    boe: float | None = Field(
        default=None, description="Barrels of oil equivalent (BOE)."
    )
    days_producing: int | None = Field(
        default=None, description="Days producing in the reporting period."
    )
    granularity: str | None = Field(
        default=None, description="Granularity label (e.g., state, well)."
    )
    area_code: str | None = Field(
        default=None, description="Sub-state area or basin code, when available."
    )
    source: str | None = Field(
        default=None, description="Reporting agency or API source label."
    )
    signature_receipt: SignatureReceipt | None = Field(
        default=None,
        description="Ed25519 cryptographic attestation receipt metadata, when present in response headers.",
    )


class OilWellProductionFetcher(
    Fetcher[OilWellProductionQueryParams, list[OilWellProductionData]]
):
    """OilPriceAPI Well Production Fetcher."""

    require_credentials = True

    @staticmethod
    def transform_query(params: dict[str, Any]) -> OilWellProductionQueryParams:
        """Transform the query parameters."""
        return OilWellProductionQueryParams(**params)

    @staticmethod
    async def aextract_data(
        query: OilWellProductionQueryParams,
        credentials: dict[str, str] | None,
        **kwargs: Any,
    ) -> list[dict[str, Any]]:
        """Extract well-production data from OilPriceAPI."""
        api_key = credentials.get("api_key") if credentials else None
        if not api_key:
            raise AuthenticationError(
                "OilPriceAPI API key is required. "
                "Create or manage a key at https://www.oilpriceapi.com/auth/signup"
            )

        headers = build_request_headers(api_key)
        params: dict[str, str] = {}

        if query.api_number:
            path = f"/well-production/wells/{query.api_number}"
        elif query.state_code:
            path = f"/well-production/states/{query.state_code}"
            if query.start_date:
                params["start_date"] = query.start_date
            if query.end_date:
                params["end_date"] = query.end_date
        else:
            path = "/well-production/states"
            if query.period:
                params["period"] = query.period

        if query.as_of:
            params["as_of"] = query.as_of

        url = f"{OILPRICEAPI_BASE_URL}{path}"
        if params:
            url = f"{url}?{urlencode(params)}"

        async with httpx.AsyncClient(timeout=30.0) as client:
            data, receipt = await OilPriceAPIFetcher._fetch_with_retry_metadata(
                client, url, headers
            )

        payload = data.get("data") if isinstance(data.get("data"), dict) else data
        records: Any = None
        for key in ("states", "data", "production", "records"):
            candidate = payload.get(key)
            if isinstance(candidate, list):
                records = candidate
                break

        if (
            not isinstance(records, list)
            or not records
            or not all(isinstance(record, dict) for record in records)
        ):
            raise ResponseSchemaError(
                "OilPriceAPI returned no usable well-production records in a successful response."
            )

        shared_context = {
            key: payload.get(key)
            for key in ("state", "api_number", "well_name", "operator", "period")
            if isinstance(payload.get(key), str) and payload.get(key)
        }
        enriched = []
        for record in records:
            merged = dict(record)
            for key, value in shared_context.items():
                if not merged.get(key):
                    merged[key] = value
            enriched.append(merged)

        return attach_signature_receipt(enriched, receipt)

    @staticmethod
    def transform_data(
        query: OilWellProductionQueryParams,
        data: list[dict[str, Any]],
        **kwargs: Any,
    ) -> list[OilWellProductionData]:
        """Transform API response to OilWellProductionData models."""
        if not data:
            raise ResponseSchemaError(
                "OilPriceAPI returned no well-production records."
            )

        results: list[OilWellProductionData] = []
        for item in data:
            if not isinstance(item, dict):
                raise ResponseSchemaError(
                    "OilPriceAPI returned a non-object well-production record."
                )

            period = item.get("period") or item.get("production_date")
            if not isinstance(period, str) or not period.strip():
                raise ResponseSchemaError(
                    "OilPriceAPI well-production record is missing its period."
                )

            results.append(
                OilWellProductionData(
                    period=period.strip(),
                    state=(
                        item["state"].strip()
                        if isinstance(item.get("state"), str) and item["state"].strip()
                        else query.state_code
                    ),
                    api_number=(
                        item["api_number"].strip()
                        if isinstance(item.get("api_number"), str)
                        and item["api_number"].strip()
                        else query.api_number
                    ),
                    well_name=(
                        item["well_name"].strip()
                        if isinstance(item.get("well_name"), str)
                        and item["well_name"].strip()
                        else None
                    ),
                    operator=(
                        item["operator"].strip()
                        if isinstance(item.get("operator"), str)
                        and item["operator"].strip()
                        else None
                    ),
                    oil_bbl=_optional_float(item.get("oil_bbl")),
                    oil_bpd=_optional_float(item.get("oil_bpd")),
                    gas_mcf=_optional_float(item.get("gas_mcf")),
                    water_bbl=_optional_float(item.get("water_bbl")),
                    boe=_optional_float(item.get("boe")),
                    days_producing=_optional_int(item.get("days_producing")),
                    granularity=(
                        item["granularity"].strip()
                        if isinstance(item.get("granularity"), str)
                        and item["granularity"].strip()
                        else None
                    ),
                    area_code=(
                        item["area_code"].strip()
                        if isinstance(item.get("area_code"), str)
                        and item["area_code"].strip()
                        else None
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
