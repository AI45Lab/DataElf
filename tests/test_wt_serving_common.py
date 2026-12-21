"""Unit tests for the shared read-only WT Serving primitives."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dataelf.integrations.wt_serving import (
    REQUIRED_ENV_VARS,
    TEST_PROFILE,
    TEST_SERVING_TABLE,
    ServingCatalog,
    create_client,
    identifier,
    mute_sdk,
    require_test_serving,
    sql_string_literal,
)


def test_import_common_layer_does_not_load_sdk(tmp_path):
    root = Path(__file__).resolve().parents[1]
    probe = (
        "import sys; import dataelf.integrations.wt_serving as m; "
        "assert 'wt_sdk' not in sys.modules and 'dldb' not in sys.modules; "
        "print(m.__file__)"
    )
    result = subprocess.run(
        [sys.executable, "-B", "-c", probe],
        cwd=tmp_path,
        env={"PYTHONPATH": str(root), "HOME": str(tmp_path)},
        text=True,
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == 0
    assert Path(result.stdout.strip()) == root / "dataelf/integrations/wt_serving/__init__.py"


def test_identifier_and_sql_literal():
    assert identifier("job-1") == "job-1"
    assert sql_string_literal("a'b") == "'a''b'"
    for bad in ("", "x\n", "x\x00", "x" * 1025):
        with pytest.raises(ValueError):
            identifier(bad)


def test_require_test_serving_enforces_test_table():
    require_test_serving(SimpleNamespace(profile=TEST_PROFILE, serving_table=TEST_SERVING_TABLE))
    with pytest.raises(ValueError):
        require_test_serving(SimpleNamespace(profile="production", serving_table=TEST_SERVING_TABLE))
    with pytest.raises(ValueError):
        require_test_serving(SimpleNamespace(profile=TEST_PROFILE, serving_table="wt_serving"))


def test_create_client_validates_env_before_importing_sdk(monkeypatch):
    monkeypatch.setenv("WT_SDK_PROFILE", "production")
    with pytest.raises(ValueError):
        create_client()

    monkeypatch.setenv("WT_SDK_PROFILE", "test")
    for key in REQUIRED_ENV_VARS:
        monkeypatch.delenv(key, raising=False)
    with pytest.raises(ValueError):
        create_client()


def test_create_client_patches_catalog_and_checks_table(tmp_path, monkeypatch):
    sdk = tmp_path / "wt_sdk"
    sdk.mkdir()
    (sdk / "__init__.py").write_text("")
    (sdk / "config.py").write_text(
        "import os\nfrom types import SimpleNamespace\n"
        "class GatewayConfig:\n"
        "    def __init__(self):\n"
        "        table = os.environ.get('WT_SDK_SERVING_TABLE', 'serving_test')\n"
        "        self.tables = SimpleNamespace(profile=os.environ.get('WT_SDK_PROFILE', 'test'), serving_table=table)\n"
        "        self.log_dldb_metrics_summary_on_close = True\n"
    )
    (sdk / "client.py").write_text(
        "import dldb.session\n"
        "class WTGatewayClient:\n"
        "    def __init__(self, *, config):\n"
        "        self.config = config\n"
        "        self.catalog_cls = dldb.session.InformationSchemaTable\n"
    )
    dldb = tmp_path / "dldb"
    dldb.mkdir()
    (dldb / "__init__.py").write_text("")
    (dldb / "session.py").write_text("InformationSchemaTable = object\n")

    root = Path(__file__).resolve().parents[1]
    env = {
        "HOME": str(tmp_path),
        "PYTHONPATH": f"{tmp_path}{os.pathsep}{root}",
        "WT_SDK_PROFILE": "test",
        **{key: "synthetic" for key in REQUIRED_ENV_VARS},
    }
    ok_script = (
        "from dataelf.integrations.wt_serving import ServingCatalog, create_client\n"
        "c = create_client()\n"
        "assert c.catalog_cls is ServingCatalog\n"
        "assert c.config.log_dldb_metrics_summary_on_close is False\n"
    )
    res = subprocess.run([sys.executable, "-B", "-c", ok_script], env=env, capture_output=True, text=True, timeout=15)
    assert res.returncode == 0, res.stderr

    bad_env = {**env, "WT_SDK_SERVING_TABLE": "wind_tunnel_serving"}
    bad_script = (
        "import pytest\n"
        "from dataelf.integrations.wt_serving import create_client\n"
        "try:\n"
        "    create_client()\n"
        "except ValueError:\n"
        "    raise SystemExit(0)\n"
        "raise SystemExit(1)\n"
    )
    res_bad = subprocess.run([sys.executable, "-B", "-c", bad_script], env=bad_env, capture_output=True, text=True, timeout=15)
    assert res_bad.returncode == 0, res_bad.stderr


def test_mute_sdk_suppresses_os_fds_and_restores(capfd):
    with mute_sdk():
        os.write(1, b"hidden-stdout")
        os.write(2, b"hidden-stderr")
    os.write(1, b"visible-stdout")
    os.write(2, b"visible-stderr")
    out, err = capfd.readouterr()
    assert out == "visible-stdout"
    assert err == "visible-stderr"


def test_serving_catalog_is_read_only_and_scoped(monkeypatch):
    record = SimpleNamespace(table_name="serving_test")
    dldb_table = SimpleNamespace(InformationSchemaRecord=lambda row: record)
    monkeypatch.setitem(sys.modules, "dldb", SimpleNamespace(table=dldb_table))
    monkeypatch.setitem(sys.modules, "dldb.table", dldb_table)

    builder = Mock()
    builder.where.return_value = builder
    builder.limit.return_value = builder
    builder.to_arrow.return_value.to_pylist.return_value = [{"table_name": "serving_test"}]
    db = Mock()
    db.open_table.return_value.search.return_value = builder

    catalog = ServingCatalog(db)
    db.open_table.assert_called_once_with("information_schema")
    db.create_table.assert_not_called()
    db.list_tables.assert_not_called()
    assert catalog.exist("serving_test") is True
    assert catalog.exist("other_table") is False
    assert catalog.get("serving_test") is record
    with pytest.raises(ValueError):
        catalog.get("other_table")


def test_layering_boundaries():
    root = Path(__file__).resolve().parents[1]
    forbidden_domain_names = ("ai_index", "finance", "trajectory_analysis", "trace2exp", "dataelf.domains")
    for path in (root / "dataelf/integrations").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for token in forbidden_domain_names:
            assert token not in text, f"Forbidden domain reference {token!r} in {path}"

    for path in (root / "dataelf/domains/trace2exp").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "trajectory_analysis" not in text, f"Cross-domain dependency on trajectory_analysis in {path}"
