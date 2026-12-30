"""Read-only WT Serving acquisition for both single-record and full-job trace2exp modes."""

from __future__ import annotations

import json
import os
import shutil
import struct
import subprocess
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from dataelf.integrations.wt_serving import (
    REQUIRED_ENV_VARS,
    TEST_PROFILE,
    TEST_SERVING_TABLE,
    create_client,
    identifier,
    mute_sdk,
    require_test_serving,
    sql_string_literal,
)


TABLE = TEST_SERVING_TABLE
METADATA_COLUMNS = (
    "id", "job_id", "session_id", "step_id", "created_at", "env_name",
    "agent_model", "reward", "is_truncated", "is_session_completed",
)
JOB_METADATA_COLUMNS = (
    "id", "job_id", "session_id", "step_id", "created_at", "dataset_type",
    "env_name", "harness", "agent_model", "reward", "is_terminal",
    "is_truncated", "is_session_completed", "is_trainable", "dataset",
)
TRACE_COLUMNS = ("chosen_trace",)
COLUMNS = METADATA_COLUMNS + TRACE_COLUMNS
_CONTROL_KEYS = frozenset({"mode", "limit", "balanced_sample", "dedup_sessions"})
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
    mode: Literal["single_record", "job_playbook"] | None = None
    limit: int | None = Field(default=None, ge=1)
    balanced_sample: bool | None = None
    dedup_sessions: bool | None = None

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

    @model_validator(mode="after")
    def valid_mode_requirements(self) -> Filters:
        if self.mode == "job_playbook" and not self.job_id:
            raise ValueError("job_playbook mode requires a non-empty job_id")
        return self

    def columns(self) -> dict[str, Any]:
        values = {
            k: v
            for k, v in self.model_dump(exclude_none=True).items()
            if k not in _CONTROL_KEYS
        }
        if "record_id" in values:
            values["id"] = values.pop("record_id")
        return values

    def predicate(self) -> str:
        parts = []
        for column, value in self.columns().items():
            if isinstance(value, str):
                parts.append(f"{column} = {sql_string_literal(value)}")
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
    try:
        require_test_serving(client.config.tables)
    except ValueError:
        raise SourceError("TRACE2EXP_WT_CONFIG") from None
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


def acquire(workspace: Path, parameters: dict, *, tool_python: str, profile: str = TEST_PROFILE) -> dict:
    """Run the SDK in a separate interpreter and keep its diagnostics out of the workspace."""
    filters = Filters.model_validate(parameters)
    binary = shutil.which(tool_python)
    if not binary or profile != TEST_PROFILE or os.environ.get("WT_SDK_PROFILE", profile) != TEST_PROFILE:
        raise SourceError("TRACE2EXP_WT_CONFIG")
    if not all(os.environ.get(name) for name in REQUIRED_ENV_VARS):
        raise SourceError("TRACE2EXP_WT_CONFIG")
    env = dict(os.environ, WT_SDK_PROFILE=profile)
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


# ---------------------------------------------------------------------------
# Full-job metadata acquisition & on-demand batch trace fetching via wt_serving
# ---------------------------------------------------------------------------

def extract_task_key(dataset_raw: Any) -> str | None:
    obj = dataset_raw
    if isinstance(obj, str):
        try:
            obj = json.loads(obj)
        except ValueError:
            return None
    if isinstance(obj, dict):
        for key in ("task_id", "bundle_task", "instance_id", "question_id", "id"):
            val = obj.get(key)
            if val is not None and str(val).strip():
                return str(val).strip().lower()
    return None


def dedup_by_session(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep Top-1 terminal/furthest snapshot per session_id."""
    by_sess: dict[str, list[dict[str, Any]]] = defaultdict(list)
    orphan: list[dict[str, Any]] = []
    for row in rows:
        sid = row.get("session_id")
        if not sid:
            orphan.append(row)
        else:
            by_sess[str(sid)].append(row)

    kept: list[dict[str, Any]] = []
    for srows in by_sess.values():
        srows.sort(
            key=lambda r: (
                1 if r.get("is_session_completed") else 0,
                1 if r.get("is_terminal") else 0,
                r.get("step_id") if isinstance(r.get("step_id"), int) else -1,
                r.get("created_at") if isinstance(r.get("created_at"), int) else -1,
            ),
            reverse=True,
        )
        kept.append(srows[0])
    kept.extend(orphan)
    kept.sort(key=lambda r: (r.get("created_at") or 0, str(r.get("id") or "")))
    return kept


def select_and_order_rows(
    rows: list[dict[str, Any]],
    *,
    limit: int | None,
    balanced: bool,
) -> list[dict[str, Any]]:
    """Select up to `limit` rows with balanced pass/fail & mixed-task pairing, interleaved for ACE."""
    if not rows:
        return []
    if not balanced and (limit is None or limit >= len(rows)):
        return list(rows)
    if not balanced and limit is not None:
        return rows[:limit]

    target = len(rows) if limit is None else min(limit, len(rows))
    by_task: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        tk = extract_task_key(r.get("dataset")) or str(r.get("id"))
        by_task[tk].append(r)

    mixed_pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
    pure_pass: list[dict[str, Any]] = []
    pure_fail: list[dict[str, Any]] = []

    for tk in sorted(by_task.keys()):
        trows = by_task[tk]
        passes = sorted(
            [r for r in trows if (r.get("reward") or 0) > 0],
            key=lambda r: r.get("step_id") or 999999,
        )
        fails = sorted(
            [r for r in trows if (r.get("reward") or 0) <= 0],
            key=lambda r: (1 if r.get("is_truncated") else 0, -(r.get("step_id") or 0)),
        )
        if passes and fails:
            mixed_pairs.append((passes[0], fails[0]))
        elif passes:
            pure_pass.append(passes[0])
        elif fails:
            pure_fail.append(fails[0])

    selected: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    max_mixed_pairs = max(1, target // 4) if mixed_pairs else 0
    for p_row, f_row in mixed_pairs[:max_mixed_pairs]:
        if len(selected) + 2 <= target:
            selected.append(p_row)
            selected.append(f_row)
            used_ids.add(str(p_row["id"]))
            used_ids.add(str(f_row["id"]))

    p_idx = 0
    f_idx = 0
    want_pass = True
    while len(selected) < target and (p_idx < len(pure_pass) or f_idx < len(pure_fail)):
        if want_pass and p_idx < len(pure_pass):
            cand = pure_pass[p_idx]
            p_idx += 1
        elif not want_pass and f_idx < len(pure_fail):
            cand = pure_fail[f_idx]
            f_idx += 1
        elif p_idx < len(pure_pass):
            cand = pure_pass[p_idx]
            p_idx += 1
        else:
            cand = pure_fail[f_idx]
            f_idx += 1
        if str(cand["id"]) not in used_ids:
            selected.append(cand)
            used_ids.add(str(cand["id"]))
        want_pass = not want_pass

    if len(selected) < target:
        for r in rows:
            if len(selected) >= target:
                break
            if str(r["id"]) not in used_ids:
                selected.append(r)
                used_ids.add(str(r["id"]))

    return selected


def fetch_job_metadata(
    job_id: str,
    *,
    limit: int | None = None,
    balanced_sample: bool = True,
    dedup_sessions: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Fetch only lightweight metadata columns for a single job_id via shared wt_serving client."""
    valid_job_id = identifier(job_id)
    predicate = f"job_id = {sql_string_literal(valid_job_id)}"
    with mute_sdk():
        client = create_client()
        try:
            require_test_serving(client.config.tables)
            meta_rows = client.query_data(
                table=TABLE,
                filter_query=predicate,
                limit=200_000,
                columns=list(JOB_METADATA_COLUMNS),
                order_by=None,
                ascending=True,
                checkout_latest=True,
                exclude_none=False,
                deserialize_json=True,
            )
        finally:
            client.close()

    raw_count = len(meta_rows)
    if dedup_sessions:
        meta_rows = dedup_by_session(meta_rows)
    dedup_count = len(meta_rows)
    chosen_meta = select_and_order_rows(meta_rows, limit=limit, balanced=balanced_sample)
    return chosen_meta, {
        "raw_job_rows": raw_count,
        "after_session_dedup": dedup_count,
        "selected_for_ace": len(chosen_meta),
    }


def fetch_traces_for_ids(record_ids: list[str], *, chunk_size: int = 40) -> dict[str, Any]:
    """Fetch chosen_trace only for the requested record_ids (on-demand per Mini-Batch)."""
    if not record_ids:
        return {}
    traces_by_id: dict[str, Any] = {}
    with mute_sdk():
        client = create_client()
        try:
            require_test_serving(client.config.tables)
            for start in range(0, len(record_ids), chunk_size):
                chunk = record_ids[start : start + chunk_size]
                in_clause = ", ".join(sql_string_literal(rid) for rid in chunk)
                trace_rows = client.query_data(
                    table=TABLE,
                    filter_query=f"id IN ({in_clause})",
                    limit=len(chunk) + 5,
                    columns=["id", "chosen_trace"],
                    order_by=None,
                    ascending=True,
                    checkout_latest=True,
                    exclude_none=False,
                    deserialize_json=True,
                )
                for tr in trace_rows:
                    traces_by_id[str(tr["id"])] = tr.get("chosen_trace")
        finally:
            client.close()
    return traces_by_id


def acquire_job_metadata(
    workspace: Path,
    parameters: dict[str, Any],
    *,
    profile: str = TEST_PROFILE,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Acquire lightweight metadata for a full WT job_id before modeling / Pi starts."""
    del workspace  # Reserved for parity with single-record acquire(); no raw traces written here.
    filters = Filters.model_validate(parameters)
    if not filters.job_id:
        raise SourceError("TRACE2EXP_SOURCE_INVALID")
    if profile != TEST_PROFILE or os.environ.get("WT_SDK_PROFILE", profile) != TEST_PROFILE:
        raise SourceError("TRACE2EXP_WT_CONFIG")
    if not all(os.environ.get(name) for name in REQUIRED_ENV_VARS):
        raise SourceError("TRACE2EXP_WT_CONFIG")
    try:
        rows, stats = fetch_job_metadata(
            filters.job_id,
            limit=filters.limit,
            balanced_sample=True if filters.balanced_sample is None else filters.balanced_sample,
            dedup_sessions=True if filters.dedup_sessions is None else filters.dedup_sessions,
        )
    except SourceError:
        raise
    except Exception:
        raise SourceError("TRACE2EXP_WT_READ_FAILED") from None
    if not rows:
        raise SourceError("TRACE2EXP_NO_RECORDS")
    return rows, stats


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
    raise SystemExit(_main())
