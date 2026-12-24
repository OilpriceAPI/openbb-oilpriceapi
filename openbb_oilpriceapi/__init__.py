"""OpenBB provider fetchers for versioned OilPriceAPI endpoints."""

from openbb_core.provider.abstract.provider import Provider
from openbb_oilpriceapi.models.oil_drilling import OilDrillingFetcher
from openbb_oilpriceapi.models.oil_futures import OilFuturesFetcher
from openbb_oilpriceapi.models.oil_historical import OilHistoricalFetcher
from openbb_oilpriceapi.models.oil_price import OilPriceAPIFetcher
from openbb_oilpriceapi.models.oil_well_production import OilWellProductionFetcher

oilpriceapi_provider = Provider(
    name="oilpriceapi",
    website="https://www.oilpriceapi.com",
    description=(
        "Source-timestamped energy and commodity price, futures, well-production, and "
        "drilling intelligence records from versioned OilPriceAPI endpoints. "
        "Dataset access depends on the API key's entitlements."
    ),
    credentials=["api_key"],
    fetcher_dict={
        "OilPrice": OilPriceAPIFetcher,
        "OilHistorical": OilHistoricalFetcher,
        "OilFutures": OilFuturesFetcher,
        "OilWellProduction": OilWellProductionFetcher,
        "OilDrilling": OilDrillingFetcher,
    },
    repr_name="OilPriceAPI",
    instructions=(
        "Create or manage a key at https://www.oilpriceapi.com/auth/signup\n"
        "Credential name: oilpriceapi_api_key"
    ),
)

__all__ = ["oilpriceapi_provider"]
