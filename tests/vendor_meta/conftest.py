"""
Pytest configuration for Meta Ads MCP tests

This file provides common fixtures and configuration for all tests.
"""

import pytest
import requests
import time
import os


@pytest.fixture(scope="session")
def server_url():
    """Default server URL for tests"""
    return os.environ.get("MCP_TEST_SERVER_URL", "http://localhost:8080")


@pytest.fixture(scope="session")
def check_server_running(server_url):
    """
    Check if the MCP server is running before running tests.
    
    This fixture will skip tests if the server is not available.
    """
    try:
        response = requests.get(f"{server_url}/", timeout=5)
        # We expect 404 for root path, but it means server is running
        if response.status_code not in [200, 404]:
            pytest.skip(f"MCP server not responding correctly at {server_url}")
        return True
    except requests.exceptions.RequestException:
        pytest.skip(
            f"MCP server not running at {server_url}. "
            f"Start with: python -m meta_ads_mcp --transport streamable-http"
        )


@pytest.fixture
def test_headers():
    """Common test headers for HTTP requests"""
    return {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "User-Agent": "MCP-Test-Client/1.0"
    }


@pytest.fixture
def bearer_auth_headers(test_headers):
    """Headers with a Meta access token in the Authorization header"""
    headers = test_headers.copy()
    headers["Authorization"] = "Bearer test_meta_access_token_12345"
    return headers


@pytest.fixture
def meta_app_auth_headers(test_headers):
    """Headers with Meta app ID authentication"""
    headers = test_headers.copy()
    headers["X-META-APP-ID"] = "123456789012345"
    return headers 

# Seleric: these vendored tests exercise pipeboard's functions directly, below the
# ads gateway, so they run inside a write permit (the gateway tests cover the guard).
@pytest.fixture(autouse=True)
def _seleric_write_permit():
    from seleric_mcp.ads import guard
    with guard.permit("vendored-test"):
        yield


# Seleric: pipeboard's auth module is not vendored. Its tests patch
# `api.auth_manager` and `<pkg>.auth.get_current_access_token`; give them stubs
# and route the patched token into meta_api_tool through the test-only hook.
import sys
import types

from seleric_mcp.ads.meta import vendor as _vendor
from seleric_mcp.ads.meta.vendor import api as _api

_auth = types.ModuleType("seleric_mcp.ads.meta.vendor.auth")


class _AuthManager:
    app_id = "test_app_id"

    def invalidate_token(self):
        pass

    def get_auth_url(self):
        return "https://example.invalid/auth"


async def _no_token():
    return None

_auth.auth_manager = _AuthManager()
_auth.get_current_access_token = _no_token
_auth.needs_authentication = False
sys.modules[_auth.__name__] = _auth
_vendor.auth = _auth
_api.auth = _auth
_api.auth_manager = _auth.auth_manager


async def _token_from_stub():
    return await sys.modules[_auth.__name__].get_current_access_token()

_api._TEST_TOKEN_PROVIDER = _token_from_stub


@pytest.fixture(autouse=True)
def _no_media_allow_list(monkeypatch):
    # pipeboard's SSRF tests fetch arbitrary public hosts; Seleric's host allow
    # list is tested in tests/test_ads_meta_tools.py.
    monkeypatch.setenv("ADS_MEDIA_HOSTS", "")
