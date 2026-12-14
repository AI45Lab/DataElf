"""Shared read-only WT Serving primitives (fail-closed to test/serving_test)."""
from __future__ import annotations

import contextlib
import os
import re
import sys
from collections.abc import Iterator
from typing import Any

from .catalog import TEST_SERVING_TABLE

TEST_PROFILE = "test"
REQUIRED_ENV_VARS = (
    "WT_SDK_DB_URI",
    "WT_SDK_S3_ENDPOINT",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
)
IDENTIFIER = re.compile(r"[^\x00-\x1f\x7f]{1,1024}\Z")


def identifier(value: str) -> str:
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise ValueError("invalid identifier")
    return value


def sql_string_literal(value: str) -> str:
    escaped = identifier(value).replace("'", "''")
    return f"'{escaped}'"


def require_test_serving(tables: Any) -> None:
    if tables.profile != TEST_PROFILE or tables.serving_table != TEST_SERVING_TABLE:
        raise ValueError("WT test serving configuration required")


@contextlib.contextmanager
def mute_sdk() -> Iterator[None]:
    """Suppress stdout/stderr including OS descriptors written by native SDK layers."""
    sys.stdout.flush()
    sys.stderr.flush()
    saved = [os.dup(fd) for fd in (1, 2)]
    try:
        with open(os.devnull, "w") as sink:
            for fd in (1, 2):
                os.dup2(sink.fileno(), fd)
            yield
    finally:
        sys.stdout.flush()
        sys.stderr.flush()
        for fd, original in zip((1, 2), saved):
            os.dup2(original, fd)
            os.close(original)


def create_client() -> Any:
    """Create a read-only WTGatewayClient locked to test/serving_test.

    Intended to be called inside a muted subprocess boundary; wt_sdk and dldb
    are imported lazily so importing this module never pulls in optional SDKs.
    """
    if os.environ.get("WT_SDK_PROFILE") != TEST_PROFILE or not all(os.getenv(k) for k in REQUIRED_ENV_VARS):
        raise ValueError("WT test environment required")

    from unittest.mock import patch

    from wt_sdk.client import WTGatewayClient
    from wt_sdk.config import GatewayConfig

    from .catalog import ServingCatalog

    config = GatewayConfig()
    require_test_serving(config.tables)
    config.log_dldb_metrics_summary_on_close = False
    # DLDB normally creates a missing information_schema during connect.
    # Replace only that constructor; never invoke the auto-creating path.
    with patch("dldb.session.InformationSchemaTable", ServingCatalog):
        return WTGatewayClient(config=config)
