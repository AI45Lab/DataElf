import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from dataelf.domains.trace2exp.source import (
    COLUMNS, METADATA_COLUMNS, TRACE_COLUMNS, Filters, SourceError, _select_one, acquire,
)


def fake_client(rows):
    tables = SimpleNamespace(profile="test", serving_table="serving_test")
    return SimpleNamespace(config=SimpleNamespace(tables=tables), query_data=Mock(return_value=rows))


def test_columns_separate_metadata_and_trace_fields():
    assert "created_at" in METADATA_COLUMNS
    assert "chosen_trace" not in METADATA_COLUMNS
    assert TRACE_COLUMNS == ("chosen_trace",)
    assert COLUMNS == METADATA_COLUMNS + TRACE_COLUMNS


def test_read_one_trajectory_with_exact_filters():
    row = {"id": "r", "job_id": "a'b", "session_id": "s", "reward": 0.800000011920929,
           "chosen_trace": [{"response": "observed", "optional": None}]}
    client = fake_client([row])
    filters = Filters(record_id="r", session_id="s", job_id="a'b", reward=0.8)
    assert _select_one(client, filters) == row
    client.query_data.assert_called_once_with(
        table="serving_test",
        filter_query="job_id = 'a''b' AND session_id = 's' AND reward = 0.800000011920929 AND id = 'r'",
        limit=1, columns=list(COLUMNS), order_by=None, ascending=True, checkout_latest=True,
        exclude_none=False, deserialize_json=True,
    )


@pytest.mark.parametrize("params", [
    {"record_id": "x\n"}, {"job_id": ""}, {"session_id": "x"*1025}, {"reward": True},
    {"reward": "1.0"}, {"reward": float("nan")}, {"reward": float("inf")},
    {"reward": 1e200}, {"filter_query": "test"}, {"table": "other"},
])
def test_invalid_filters(params):
    with pytest.raises(ValidationError):
        Filters.model_validate(params)


@pytest.mark.parametrize(("rows", "code"), [
    ([], "TRACE2EXP_NO_RECORDS"),
    ([{"id": "r"}, {"id": "r2"}], "TRACE2EXP_SOURCE_INVALID"),
    ([{"id": ""}], "TRACE2EXP_SOURCE_INVALID"),
    ([{"id": "r", "reward": True}], "TRACE2EXP_SOURCE_INVALID"),
    ([{"id": "r", "reward": 0}], "TRACE2EXP_SOURCE_INVALID"),
])
def test_empty_and_mismatched_rows(rows, code):
    with pytest.raises(SourceError) as error:
        _select_one(fake_client(rows), Filters(reward=1))
    assert error.value.code == code


def test_only_test_serving_is_queried():
    client = fake_client([])
    client.config.tables.serving_table = "wt_serving"
    with pytest.raises(SourceError):
        _select_one(client, Filters())
    client.query_data.assert_not_called()


def test_sdk_process_returns_large_trace_and_suppresses_diagnostics(tmp_path, monkeypatch, capfd):
    sdk = tmp_path / "wt_sdk"
    sdk.mkdir()
    (sdk / "__init__.py").touch()
    (sdk / "config.py").write_text(
        "from types import SimpleNamespace\n"
        "class GatewayConfig:\n"
        "    tables = SimpleNamespace(profile='test', serving_table='serving_test')\n"
    )
    (sdk / "client.py").write_text(
        "import os\n"
        "from datetime import datetime, timezone\n"
        "class WTGatewayClient:\n"
        "    def __init__(self, *, config):\n"
        "        self.config = config\n"
        "    def query_data(self, **kwargs):\n"
        "        os.write(1, os.environ['AWS_SECRET_ACCESS_KEY'].encode())\n"
        "        return [{'id': 'r', 'reward': 0, 'created_at': datetime(2026, 12, 11, tzinfo=timezone.utc), 'chosen_trace': [{'text': 'x'*100000}]}]\n"
        "    def close(self):\n"
        "        os.write(2, b'test SDK diagnostic')\n"
    )
    dldb = tmp_path / "dldb"
    dldb.mkdir()
    (dldb / "__init__.py").touch()
    (dldb / "session.py").write_text("InformationSchemaTable = object\n")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(tmp_path), os.getenv("PYTHONPATH", "")]))
    for key in ("WT_SDK_DB_URI", "WT_SDK_S3_ENDPOINT", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.setenv(key, "test-secret")
    monkeypatch.delenv("WT_SDK_PROFILE", raising=False)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    row = acquire(workspace, {"reward": 0}, tool_python=sys.executable)
    assert len(row["chosen_trace"][0]["text"]) == 100000
    assert row["created_at"] == "2026-12-11T00:00:00+00:00"
    assert "test-secret" not in json.dumps(row)
    assert capfd.readouterr() == ("", "")
    assert list(workspace.iterdir()) == []

    with pytest.raises(SourceError) as err:
        acquire(workspace, {"reward": 0}, tool_python=sys.executable, profile="production")
    assert err.value.code == "TRACE2EXP_WT_CONFIG"
