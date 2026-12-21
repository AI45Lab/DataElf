"""Minimal shared WT Serving read-only integration primitives."""
from __future__ import annotations

from .catalog import TEST_SERVING_TABLE, ServingCatalog
from .client import (
    IDENTIFIER,
    REQUIRED_ENV_VARS,
    TEST_PROFILE,
    create_client,
    identifier,
    mute_sdk,
    require_test_serving,
    sql_string_literal,
)

__all__ = [
    "IDENTIFIER",
    "REQUIRED_ENV_VARS",
    "ServingCatalog",
    "TEST_PROFILE",
    "TEST_SERVING_TABLE",
    "create_client",
    "identifier",
    "mute_sdk",
    "require_test_serving",
    "sql_string_literal",
]
