"""The only WT query boundary. Never accept table names or query text from tools."""
from __future__ import annotations

import json
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, StrictFloat, StrictInt, StrictStr

from dataelf.integrations.wt_serving import (
    IDENTIFIER,
    create_client,
    identifier,
    require_test_serving,
    sql_string_literal,
)

MAX_LIMIT = 20
MAX_OUTPUT_BYTES = 64 * 1024
TrajectoryField = Literal["messages", "response", "chosen_trace", "rejected_trace", "meta_json"]
TRAJECTORY_COLUMNS: tuple[TrajectoryField, ...] = ("messages", "response", "chosen_trace", "rejected_trace", "meta_json")
COLUMNS = (
    "id", "job_id", "session_id", "step_id", "created_at", "source_updated_at",
    "serving_updated_at", "is_terminal", "is_truncated", "is_session_completed",
    "is_trainable", "step_reward", "reward",
)


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Search(Arguments):
    reward: StrictInt | StrictFloat | None = Field(default=None, allow_inf_nan=False)
    job_id: StrictStr | None = None
    session_id: StrictStr | None = None
    limit: StrictInt = Field(default=5, ge=1, le=MAX_LIMIT)


class Get(Arguments):
    record_id: StrictStr
    job_id: StrictStr | None = None
    fields: list[TrajectoryField] = Field(
        default_factory=lambda: list(TRAJECTORY_COLUMNS), min_length=1, max_length=5,
    )


MODELS: dict[str, type[Arguments]] = {"wt_search_records": Search, "wt_get_record": Get}


def validate(tool: str, arguments: Any) -> Arguments:
    request = MODELS[tool].model_validate(arguments)
    for key, value in request.model_dump().items():
        if key in {"record_id", "job_id", "session_id"} and value is not None:
            identifier(value)
    return request


class QueryClient(Protocol):
    config: Any

    def query_data(self, **kwargs: Any) -> list[dict[str, Any]]: ...


def json_bytes(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, allow_nan=False,
                          separators=(",", ":")).encode("utf-8"))


def bounded_result(rows: list[dict[str, Any]], limit: int, columns: tuple[str, ...]) -> dict[str, Any]:
    # Preserve SDK values and absent/null distinctions. Omit entire fields only
    # when necessary; never rewrite or slice a WT message/trace into a new format.
    records = [{key: row[key] for key in columns if key in row} for row in rows[:limit]]
    result: dict[str, Any] = {
        "records": records, "limit": limit, "truncated": len(rows) > limit,
        "omitted_fields": [], "omitted_records": max(0, len(rows) - limit),
    }
    while json_bytes(result) > MAX_OUTPUT_BYTES:
        candidates = [(json_bytes(record[key]), index, key)
                      for index, record in enumerate(records)
                      for key in TRAJECTORY_COLUMNS if key in record]
        if candidates:
            _, index, key = max(candidates)
            del records[index][key]
            result["omitted_fields"].append({"record_index": index, "field": key})
        elif records:
            records.pop()
            result["omitted_records"] += 1
        else:
            raise ValueError("output budget exceeded")
        result["truncated"] = True
    return result


class ServingAdapter:
    def __init__(self, client: QueryClient):
        self._client = client
        self._check_table()

    def _check_table(self) -> None:
        require_test_serving(self._client.config.tables)

    def call(self, tool: str, arguments: Any) -> dict[str, Any]:
        request = validate(tool, arguments)
        self._check_table()
        predicates = []
        for field in ("job_id", "session_id"):
            value = getattr(request, field, None)
            if value is not None:
                predicates.append(f"{field} = {sql_string_literal(value)}")
        limit = getattr(request, "limit", 1)
        if isinstance(request, Get):
            predicates.append(f"id = {sql_string_literal(request.record_id)}")
        if isinstance(request, Search) and request.reward is not None:
            predicates.append(f"reward = {request.reward!r}")
        columns: tuple[str, ...] = COLUMNS
        if isinstance(request, Get):
            columns += tuple(field for field in TRAJECTORY_COLUMNS if field in request.fields)
        config = self._client.config
        rows = self._client.query_data(
            table=config.tables.serving_table,
            filter_query=" AND ".join(predicates) or "id IS NOT NULL",
            limit=limit, columns=list(columns),
            order_by=None,
            ascending=True, checkout_latest=True, exclude_none=False,
            deserialize_json=True,
        )
        return bounded_result(rows, limit, columns)
