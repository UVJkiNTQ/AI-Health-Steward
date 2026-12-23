"""Keep the test suite away from real health data.

USERDATA_DIR defaults to ~/Documents/健康管家 and, in Docker, is the bind-mounted
userdata folder. Some tests really write and delete files there, so running
pytest used to empty the user's own report folders while still passing.

The two variables must be set before anything imports ``app``: the settings are
cached and ``app.api.routes.reports`` creates UPLOAD_DIR at import time. Values
already present in the environment or in .env are overridden on purpose, because
those are exactly the ones that point at real data.
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

_data_root = tempfile.TemporaryDirectory(prefix="health-steward-tests-")

os.environ["USERDATA_DIR"] = str(Path(_data_root.name) / "userdata")
os.environ["UPLOAD_DIR"] = str(Path(_data_root.name) / "uploads")


def pytest_unconfigure() -> None:
    _data_root.cleanup()
