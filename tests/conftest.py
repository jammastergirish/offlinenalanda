"""Load offlinenalanda.py once, with its home folder pointed at a throwaway directory."""
import importlib.util
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


@pytest.fixture(scope="session")
def on(tmp_path_factory):
    home = tmp_path_factory.mktemp("home")
    os.environ["OFFLINENALANDA_HOME"] = str(home)
    spec = importlib.util.spec_from_file_location("offlinenalanda", ROOT / "offlinenalanda.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeResponse:
    """Stands in for what urllib returns, so tests never touch the internet."""

    def __init__(self, body=b"", headers=None, status=200):
        self.body, self.headers, self.status = body, headers or {}, status

    def read(self, n=-1):
        if n is None or n < 0:
            out, self.body = self.body, b""
        else:
            out, self.body = self.body[:n], self.body[n:]
        return out

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False
