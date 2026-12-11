"""Single-record WT Serving acquisition, before any Pi process starts."""

from __future__ import annotations

import json
import os
import shutil
import struct
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, field_validator

from dataelf.domains.trajectory_analysis.tools.wt_serving.adapter import create_client, identifier
from dataelf.domains.trajectory_analysis.tools.wt_serving.bridge import mute_sdk


TABLE = "serving_test"
METADATA_COLUMNS = (
    "id", "job_id", "session_id", "step_id", "created_at", "env_name",
    "agent_model", "reward", "is_truncated", "is_session_completed",
)
TRACE_COLUMNS = ("chosen_trace",)
COLUMNS = METADATA_COLUMNS + TRACE_COLUMNS
_ERRORS = {
    "TRACE2EXP_WT_CONFIG": "The WT test profile, SDK interpreter and connection settings are required.",
    "TRACE2EXP_WT_READ_FAILED": "The WT SDK could not read the selected trajectory.",
    "TRACE2EXP_NO_RECORDS": "No WT record matched the supplied filters.",
    "TRACE2EXP_SOURCE_INVALID": "The WT response does not match the requested single record.",
}


class SourceError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(_ERRORS[code])


def _float32(value: int | float) -> float:
    """WT stores reward as Arrow float32, including when queried with a decimal."""
    return struct.unpack("!f", struct.pack("!f", value))[0]


class Filters(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False, hide_input_in_errors=True)

    job_id: str | None = None
    session_id: str | None = None
    record_id: str | None = None
    reward: int | float | None = None

    @field_validator("record_id", "job_id", "session_id")
    @classmethod
    def valid_identifier(cls, value: str | None) -> str | None:
        return identifier(value) if value is not None else None

    @field_validator("reward")
    @classmethod
    def valid_reward(cls, value: int | float | None) -> int | float | None:
        if value is not None:
            try:
                _float32(value)
            except (OverflowError, struct.error) as exc:
                raise ValueError("reward must fit the WT float32 column") from exc
        return value

    def columns(self) -> dict[str, Any]:
        values = self.model_dump(exclude_none=True)
        if "record_id" in values:
            values["id"] = values.pop("record_id")
        return values

    def predicate(self) -> str:
        parts = []
        for column, value in self.columns().items():
            if isinstance(value, str):
                escaped = value.replace("'", "''")
                parts.append(f"{column} = '{escaped}'")
            else:
                # Send the exact stored value even if the query engine widens
                # the Arrow float32 column for comparison with its SQL literal.
                parts.append(f"{column} = {_float32(value)!r}")
        return " AND ".join(parts) or "id IS NOT NULL"


def validate_row(row: dict, filters: Filters) -> dict:
    if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"].strip():
        raise SourceError("TRACE2EXP_SOURCE_INVALID")
    for column, expected in filters.columns().items():
        actual = row.get(column)
        if column == "reward":
            try:
                matches = type(actual) in (int, float) and _float32(actual) == _float32(expected)
            except (OverflowError, struct.error):
                matches = False
        else:
            matches = actual == expected
        if not matches:
            raise SourceError("TRACE2EXP_SOURCE_INVALID")
    return row


def _select_one(client, filters: Filters) -> dict:
    tables = client.config.tables
    if tables.profile != "test" or tables.serving_table != TABLE:
        raise SourceError("TRACE2EXP_WT_CONFIG")
    rows = client.query_data(
        table=TABLE, filter_query=filters.predicate(), limit=1, columns=list(COLUMNS),
        order_by=None, ascending=True, checkout_latest=True, exclude_none=False,
        deserialize_json=True,
    )
    if rows == []:
        raise SourceError("TRACE2EXP_NO_RECORDS")
    if not isinstance(rows, list) or len(rows) != 1:
        raise SourceError("TRACE2EXP_SOURCE_INVALID")
    return validate_row(rows[0], filters)


def acquire(workspace: Path, parameters: dict, *, tool_python: str) -> dict:
    """Run the SDK in a separate interpreter and keep its diagnostics out of the workspace."""
    filters = Filters.model_validate(parameters)
    binary = shutil.which(tool_python)
    if not binary or os.environ.get("WT_SDK_PROFILE", "test") != "test":
        raise SourceError("TRACE2EXP_WT_CONFIG")
    required = ("WT_SDK_DB_URI", "WT_SDK_S3_ENDPOINT", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY")
    if not all(os.environ.get(name) for name in required):
        raise SourceError("TRACE2EXP_WT_CONFIG")
    env = dict(os.environ, WT_SDK_PROFILE="test")
    # Editable/source checkouts must work from the job directory, including
    # with a separate SDK interpreter. Avoid loading modules from the workspace.
    import_paths = [str(Path(__file__).resolve().parents[3])]
    import_paths.extend(str(Path(item).resolve()) for item in env.get("PYTHONPATH", "").split(os.pathsep) if item)
    env["PYTHONPATH"] = os.pathsep.join(import_paths)
    try:
        result = subprocess.run(
            [str(Path(binary).absolute()), "-B", "-P", "-m", "dataelf.domains.trace2exp.source"],
            cwd=workspace, env=env, input=filters.model_dump_json().encode(),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=60, check=True,
        )
        response = json.loads(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        raise SourceError("TRACE2EXP_WT_READ_FAILED") from None
    if not isinstance(response, dict):
        raise SourceError("TRACE2EXP_SOURCE_INVALID")
    error = response.get("error")
    if isinstance(error, str) and error in _ERRORS:
        raise SourceError(error)
    return validate_row(response.get("row"), filters)


def _json_default(value: Any) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError(f"Unsupported WT field type: {type(value).__name__}")


def _main() -> None:
    try:
        filters = Filters.model_validate_json(sys.stdin.buffer.read())
        with mute_sdk():
            client = create_client()
            try:
                row = _select_one(client, filters)
            finally:
                client.close()
        output = json.dumps({"row": row}, ensure_ascii=False, allow_nan=False, default=_json_default)
    except SourceError as exc:
        output = json.dumps({"error": exc.code})
    except Exception:
        # SDK exceptions and native diagnostics can embed connection secrets.
        output = json.dumps({"error": "TRACE2EXP_WT_READ_FAILED"})
    sys.stdout.write(output)


if __name__ == "__main__":
    _main()
