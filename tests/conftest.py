"""Pytest configuration for real Synology Download Station testing."""

import builtins
import sys
from pathlib import Path

import pytest

# This suite prints emoji in its session banners and in many test modules. On a
# console using a legacy codepage (Windows cp1252 is the common case) that
# raises UnicodeEncodeError, which pytest reports as INTERNALERROR and which
# aborts the whole run before a single test executes -- decorative output
# taking down the suite. Reconfiguring sys.stdout at import time does not help,
# because pytest replaces the stream with its own capture object afterwards.
#
# Shadowing `print` inside conftest alone is not enough: each test module is a
# separate module namespace, so `tests/test_nfs.py` etc. still resolve the
# built-in function and hit the same cp1252 stream (pytest.ini enables `-s`).
# Replacing `builtins.print` globally makes every module -- conftest and all
# collected tests -- use the encoding-safe shim. Encode defensively at each
# call instead of once at import time.
_builtin_print = builtins.print


def _safe_print(*args, **kwargs):
    """print() that degrades unencodable characters instead of raising.

    Handles explicit ``file=`` destinations, string-valued ``sep``/``end``,
    and falsey explicit streams correctly — pre-sanitises before the first
    write to avoid a partial-write-then-retry cycle.
    """
    # Only treat an absent or explicitly-None file= as the default stream; a
    # falsey explicit stream (encoding attribute or __bool__ both exist) is
    # still a valid destination and must not be replaced by sys.stdout.
    if "file" in kwargs and kwargs["file"] is not None:
        output = kwargs["file"]
    else:
        output = sys.stdout

    encoding = getattr(output, "encoding", None)
    if encoding is None:
        # An encoding-less stream (e.g. io.StringIO) accepts Unicode directly,
        # so bypass codec sanitization rather than corrupting text to ASCII.
        _builtin_print(*args, **kwargs)
        return

    def _safe(val):
        return str(val).encode(encoding, errors="replace").decode(encoding, errors="replace")

    safe_args = [_safe(a) for a in args]
    safe_kwargs = dict(kwargs)
    for key in ("sep", "end"):
        val = safe_kwargs.get(key)
        if isinstance(val, str):
            safe_kwargs[key] = _safe(val)
    _builtin_print(*safe_args, **safe_kwargs)


builtins.print = _safe_print

# The destructive-confirmation gate is part of the server under test, but most
# of the suite exercises handlers directly and has no client that can answer a
# 2026-07-28 form. Default it off; suites that test the gate itself opt in with
# @pytest.mark.confirmation (see test_confirmation_flow.py).
@pytest.fixture(autouse=True)
def _confirmation_gate_default_off(request, monkeypatch):
    if request.node.get_closest_marker("confirmation"):
        return
    # Patch the object the server actually reads. tests/test_config.py reloads
    # the config module, after which `from config import config` yields a
    # different singleton than mcp_server's binding; patching only the fresh
    # one left the server reading an unpatched copy and the gate firing.
    import mcp_server

    monkeypatch.setattr(mcp_server.config, "confirm_mode", "off")
    import config as config_module

    if config_module.config is not mcp_server.config:
        monkeypatch.setattr(config_module.config, "confirm_mode", "off")


# Any documented switch that changes the tool catalog leaks in the same way:
# config reads .env at construction, so a developer who sets one there breaks
# every test that asserts on the catalog, for a reason they cannot see. Pin the
# catalog-affecting defaults here so the suite is hermetic; a test exercising a
# switch sets it itself, and its monkeypatch runs after this fixture so it wins.
#
# MCP_DISABLED_TOOL_DOMAINS was 73 tests across four files; MCP_TOOL_PROFILE
# (read_only) was 132 across seven. Both singletons are patched for the same
# reason as the confirmation gate above: tests/test_config.py reloads the
# config module, after which `from config import config` is a fresh object.
@pytest.fixture(autouse=True)
def _catalog_settings_are_hermetic(monkeypatch):
    import config as config_module
    import mcp_server

    targets = [mcp_server.config]
    if config_module.config is not mcp_server.config:
        targets.append(config_module.config)
    for cfg in targets:
        monkeypatch.setattr(cfg, "disabled_tool_domains", ())
        monkeypatch.setattr(cfg, "tool_profile", "full")
        monkeypatch.setattr(cfg, "upload_dir", "")




# Add src directory to Python path
src_path = Path(__file__).parent.parent / "src"
sys.path.insert(0, str(src_path))

# Import our modules
from auth.synology_auth import SynologyAuth
from config import config
from downloadstation.synology_downloadstation import SynologyDownloadStation


@pytest.fixture(scope="session")
def env_check():
    """Check environment setup before running tests."""
    if not config.has_synology_credentials():
        pytest.skip(
            "❌ Missing Synology credentials in .env file. Required: SYNOLOGY_URL, SYNOLOGY_USERNAME, SYNOLOGY_PASSWORD"
        )

    # Validate configuration
    errors = config.validate_config()
    if errors:
        pytest.fail(f"❌ Configuration errors: {', '.join(errors)}")

    print(f"\n✅ Environment ready: {config.synology_url}")
    return True


@pytest.fixture(scope="session")
def synology_auth(env_check):
    """Authenticate with Synology and return auth instance."""
    print(f"🔐 Authenticating with {config.synology_url}...")

    auth = SynologyAuth(config.synology_url)

    # Attempt login to Download Station
    try:
        result = auth.login_download_station(config.synology_username, config.synology_password)

        if not result.get("success"):
            pytest.fail(f"❌ Download Station login failed: {result}")

        print(f"✅ Authenticated as {config.synology_username}")
        return auth

    except Exception as e:
        pytest.fail(f"❌ Authentication error: {e}")


@pytest.fixture(scope="session")
def session_info(synology_auth):
    """Get session information from successful authentication."""
    # Re-login to get fresh session data
    result = synology_auth.login_download_station(
        config.synology_username, config.synology_password
    )

    if not result.get("success"):
        pytest.fail(f"❌ Failed to get session info: {result}")

    session_data = {
        "base_url": config.synology_url,
        "session_id": result["data"]["sid"],
        # Present when DSM honors enable_syno_token=yes (DSM 7.3.2+); None otherwise.
        "syno_token": result["data"].get("synotoken"),
        "auth": synology_auth,
    }

    print(f"✅ Session ID: {session_data['session_id'][:10]}...")

    yield session_data

    # Cleanup: logout when tests complete
    try:
        # Use the improved logout method - it will use current session info automatically
        logout_result = synology_auth.logout()

        if logout_result.get("success"):
            print("✅ Logged out successfully")
        else:
            error_info = logout_result.get("error", {})
            error_code = error_info.get("code", "unknown")
            error_msg = error_info.get("message", "Unknown error")

            # Handle expected session expiration gracefully
            if error_code in ["105", "106", "no_session"]:
                print("⚠️  Session already expired or invalid (this is normal)")
            else:
                print(f"⚠️  Logout failed: {error_code} - {error_msg}")

    except Exception as e:
        print(f"⚠️  Logout exception: {e}")


@pytest.fixture
def download_station(session_info):
    """Get working Download Station client."""
    ds = SynologyDownloadStation(
        session_info["base_url"],
        session_info["session_id"],
        syno_token=session_info.get("syno_token"),
    )

    # Quick connectivity test
    try:
        info = ds.get_info()
        print(f"✅ Download Station ready: {info.get('version_string', 'Connected')}")
        return ds
    except Exception as e:
        pytest.fail(f"❌ Download Station not accessible: {e}")


@pytest.fixture
def sample_download_url():
    """Provide a safe test download URL."""
    # Small, legitimate test file (Ubuntu torrent)
    return "https://releases.ubuntu.com/22.04/ubuntu-22.04.3-desktop-amd64.iso.torrent"


@pytest.fixture
def test_destination(download_station):
    """Get a valid test destination folder."""
    # Check common destinations and return the first one that exists
    common_destinations = download_station.get_common_destinations()

    for dest in common_destinations:
        if download_station._check_destination_exists(dest):
            print(f"✅ Using test destination: {dest}")
            return dest

    # If no common destinations exist, use 'downloads' and hope for the best
    print("⚠️  No common destinations found, using 'downloads'")
    return "downloads"


# Test markers for categorizing tests
def pytest_configure(config):
    """Configure custom pytest markers."""
    config.addinivalue_line(
        "markers", "confirmation: needs the destructive-confirmation gate ON (default mrtr)"
    )
    config.addinivalue_line("markers", "real_nas: tests that require real NAS connection")
    config.addinivalue_line("markers", "destructive: tests that modify NAS state")
    config.addinivalue_line("markers", "slow: tests that may take a long time")


def pytest_addoption(parser):
    """Require an explicit opt-in before tests may modify a real NAS."""
    parser.addoption(
        "--run-destructive",
        action="store_true",
        default=False,
        help="run tests marked destructive against the configured NAS",
    )


# Custom test collection - only run if credentials are available
def pytest_collection_modifyitems(config, items):
    """Modify test collection based on environment.

    Only skip tests marked as 'real_nas' when no credentials are available.
    Unit tests that don't require a NAS will still run.
    """
    # Check if we have credentials before collecting tests
    # Note: config here is pytest's config object, not our global config
    from config import config as synology_config

    run_destructive = config.getoption("--run-destructive")
    for item in items:
        if "real_nas" in item.keywords and not synology_config.has_synology_credentials():
            item.add_marker(pytest.mark.skip(reason="No Synology credentials configured"))
        if "destructive" in item.keywords and not run_destructive:
            item.add_marker(
                pytest.mark.skip(reason="Pass --run-destructive to modify the configured NAS")
            )


# Helpful output
def pytest_sessionstart(session):
    """Print helpful information at test session start."""
    print("\n" + "=" * 60)
    print("🏠 SYNOLOGY MCP SERVER INTEGRATION TESTS")
    print("=" * 60)

    if config.has_synology_credentials():
        print(f"📡 Target NAS: {config.synology_url}")
        print(f"👤 Username: {config.synology_username}")
        print(f"🔒 SSL Verify: {config.verify_ssl}")
    else:
        print("❌ No credentials found - tests will be skipped")
        print("💡 Create .env file with: SYNOLOGY_URL, SYNOLOGY_USERNAME, SYNOLOGY_PASSWORD")

    print("=" * 60)


def pytest_sessionfinish(session, exitstatus):
    """Print summary at test session end."""
    print("\n" + "=" * 60)
    if exitstatus == 0:
        print("✅ All tests completed successfully!")
    else:
        print("⚠️  Some tests failed - check output above")
    print("=" * 60)
