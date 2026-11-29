"""The suite's in-process server never touches the checkout's data/ (issue #186)."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

CHECKOUT_DATA = (Path(__file__).resolve().parents[1] / "data").resolve()


@pytest.mark.skipif("IRIS_DATA_DIR" in os.environ, reason="the run chose its own data directory")
def test_the_server_imported_by_tests_keeps_its_data_out_of_the_checkout():
    import server

    for path in (server._DATA_DIR, server.app.state.data_dir, server.app.state.users_db_path):
        assert not Path(path).resolve().is_relative_to(CHECKOUT_DATA), path
    # Servers that tests start in a subprocess keep the data/ they are given.
    assert "IRIS_DATA_DIR" not in os.environ
