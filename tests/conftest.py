import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from marinewx import logutil  # noqa: E402

logutil.setup_logging("DEBUG")


def pytest_addoption(parser):
    parser.addoption("--soak", action="store_true", default=False, help="run the long soak test")
    parser.addoption("--soak-seconds", type=float, default=3600.0)


def pytest_collection_modifyitems(config, items):
    if config.getoption("--soak"):
        return
    skip = pytest.mark.skip(reason="soak test: run with --soak (make soak)")
    for item in items:
        if "soak" in item.keywords:
            item.add_marker(skip)


@pytest.fixture
def data_dir(tmp_path):
    d = tmp_path / "data"
    d.mkdir()
    return str(d)
