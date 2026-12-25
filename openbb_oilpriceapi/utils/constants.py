"""OilPriceAPI constants and symbol mappings."""

from typing import Literal

# Base URL for OilPriceAPI
OILPRICEAPI_BASE_URL = "https://api.oilpriceapi.com/v1"

# Public Ed25519 JWKS endpoint for response attestation verification
OILPRICEAPI_JWKS_URL = "https://api.oilpriceapi.com/.well-known/jwks.json"

# Mapping from OpenBB symbols to OilPriceAPI commodity codes
SYMBOL_MAPPING: dict[str, str] = {
    # Crude Oil
    "WTI": "WTI_USD",
    "BRENT": "BRENT_CRUDE_USD",
    "URALS": "URALS_CRUDE_USD",
    "DUBAI": "DUBAI_CRUDE_USD",
    # Natural Gas
    "NG": "NATURAL_GAS_USD",
    "NG_EU": "DUTCH_TTF_EUR",
    "NG_UK": "NATURAL_GAS_GBP",
    # Coal
    "COAL": "COAL_USD",
    # Diesel/Gasoline
    "DIESEL_US": "DIESEL_USD",
    "GASOLINE_US": "GASOLINE_USD",
}

# Reverse mapping for transforming API responses
REVERSE_SYMBOL_MAPPING: dict[str, str] = {v: k for k, v in SYMBOL_MAPPING.items()}

# List of available symbols for validation
AVAILABLE_SYMBOLS: list[str] = list(SYMBOL_MAPPING.keys())

# Mapping from OpenBB futures symbols to versioned OilPriceAPI /v1/futures/<slug> paths
FUTURES_CONTRACT_MAPPING: dict[str, str] = {
    "BRENT": "ice-brent",
    "WTI": "ice-wti",
    "GASOIL": "ice-gasoil",
    "NG": "natural-gas",
    "EUA_CARBON": "eua-carbon",
    "UK_CARBON": "uk-carbon",
    "TTF": "ttf-gas",
    "JKM": "lng-jkm",
    "GOLD": "gold",
    "NBP": "nbp-gas",
    "IRISH_POWER": "irish-power",
}

# Daily settlement curves: the base route returns the whole curve, and there is
# no /curve route.
SETTLEMENT_CURVE_SYMBOLS: set[str] = {"NBP", "IRISH_POWER"}

REVERSE_FUTURES_CONTRACT_MAPPING: dict[str, str] = {
    v: k for k, v in FUTURES_CONTRACT_MAPPING.items()
}

AVAILABLE_FUTURES_SYMBOLS: list[str] = list(FUTURES_CONTRACT_MAPPING.keys())

# Versioned /v1/drilling-intelligence datasets
DRILLING_DATASET_PATHS: dict[str, str] = {
    "summary": "summary",
    "frac_spreads": "frac-spreads",
    "duc_wells": "duc-wells",
    "completions": "completions",
    "wells_drilled": "wells-drilled",
    "well_permits": "well-permits",
}

AVAILABLE_DRILLING_DATASETS: list[str] = list(DRILLING_DATASET_PATHS.keys())

# Type for symbol literals (for type hints)
SymbolType = Literal[
    "WTI",
    "BRENT",
    "URALS",
    "DUBAI",
    "NG",
    "NG_EU",
    "NG_UK",
    "COAL",
    "DIESEL_US",
    "GASOLINE_US",
]
