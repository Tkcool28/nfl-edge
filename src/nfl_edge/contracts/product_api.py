"""Strict product-version dispatch; never upgrade, downgrade, or coerce artifacts."""

from typing import Any

from nfl_edge.contracts.common_v1 import ContractValidationError, require_map, require_string
from nfl_edge.contracts.product_api_v1 import validate_product_snapshot as validate_v1
from nfl_edge.contracts.product_api_v2 import validate_product_snapshot as validate_v2

PRODUCT_SCHEMA_V2 = "NFL_EDGE_PRODUCT_API_V2"
_VALIDATORS = {"NFL_EDGE_PRODUCT_API_V1": validate_v1, PRODUCT_SCHEMA_V2: validate_v2}


def product_schema_filename(schema_version: str) -> str:
    """Select a checked-in schema only for an explicitly supported identity."""
    require_string(schema_version, "product.schema_version")
    if schema_version not in _VALIDATORS:
        raise ContractValidationError(f"unsupported product.schema_version: {schema_version!r}")
    return f"{schema_version}.schema.json"


def validate_product_snapshot(payload: Any) -> dict[str, Any]:
    obj = require_map(payload, "product")
    version = require_string(obj.get("schema_version"), "product.schema_version")
    product_schema_filename(version)
    return _VALIDATORS[version](obj)
