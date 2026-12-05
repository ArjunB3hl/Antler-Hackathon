import os

import pytest

from .http_harness import LocalAPI


@pytest.fixture
def local_api():
    """Send one normal request to the app under test."""
    return LocalAPI(os.environ.get("APP_BASE_URL", "http://127.0.0.1:8080"))


@pytest.fixture
def send_together(local_api):
    """Release two independent requests and return replies in caller order."""
    return local_api.send_together
