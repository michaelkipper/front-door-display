"""Tests for the Lutron Caséta integration module and routes."""

from __future__ import annotations

import asyncio
import logging as py_logging
from unittest.mock import AsyncMock, MagicMock, patch
import pytest

import lutron
import server


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def reset_lutron_state():
    """Reset module-level Lutron state before and after each test."""
    lutron.stop_lutron()
    lutron._bridge = None
    lutron._active_host = None
    lutron._is_connected = False
    lutron._stopping = False
    lutron._last_error_log = 0.0
    lutron._pylutron_warning_filter.reset()
    lutron._cached_state = {
        "devices": [],
        "scenes": [],
        "timestamp": 0.0,
    }
    yield
    lutron.stop_lutron()
    lutron._bridge = None
    lutron._active_host = None
    lutron._is_connected = False
    lutron._stopping = False
    lutron._pylutron_warning_filter.reset()
    lutron._cached_state = {
        "devices": [],
        "scenes": [],
        "timestamp": 0.0,
    }


# ---------------------------------------------------------------------------
# Formatting & Helpers Tests
# ---------------------------------------------------------------------------

class TestLutronHelpers:
    def test_clean_device_name(self):
        assert lutron._clean_device_name("Living_Room_Ceiling") == "Living Room Ceiling"
        assert lutron._clean_device_name("Porch") == "Porch"
        assert lutron._clean_device_name("") == "Unknown Light"

    def test_format_device_dimmer(self):
        raw = {
            "name": "Front_Porch",
            "type": "WallDimmer",
            "current_state": 75,
            "zone": "12",
        }
        formatted = lutron._format_device("2", raw)
        assert formatted["id"] == "2"
        assert formatted["name"] == "Front Porch"
        assert formatted["type"] == "WallDimmer"
        assert formatted["is_on"] is True
        assert formatted["level"] == 75
        assert formatted["is_dimmable"] is True
        assert formatted["zone"] == "12"

    def test_format_device_switch_off(self):
        raw = {
            "name": "Garage_Light",
            "type": "WallSwitch",
            "current_state": 0,
        }
        formatted = lutron._format_device("3", raw)
        assert formatted["id"] == "3"
        assert formatted["name"] == "Garage Light"
        assert formatted["is_on"] is False
        assert formatted["level"] == 0
        assert formatted["is_dimmable"] is False

    def test_format_scene(self):
        raw = {"name": "Evening_Relax"}
        formatted = lutron._format_scene("101", raw)
        assert formatted["id"] == "101"
        assert formatted["name"] == "Evening Relax"


# ---------------------------------------------------------------------------
# Configuration, mDNS Discovery & Log Filter Tests
# ---------------------------------------------------------------------------

class TestConfiguration:
    def test_is_configured_true_with_certs_even_when_ip_empty(self):
        with patch.object(lutron, "LUTRON_BRIDGE_IP", ""), \
             patch("os.path.isfile", side_effect=lambda path: "caseta" in path):
            assert lutron.is_configured() is True

    def test_is_configured_false_when_certs_missing(self):
        with patch.object(lutron, "LUTRON_BRIDGE_IP", "192.168.2.50"), \
             patch("os.path.isfile", return_value=False):
            assert lutron.is_configured() is False

    def test_is_connected(self):
        assert lutron.is_connected() is False
        lutron._is_connected = True
        lutron._bridge = MagicMock()
        assert lutron.is_connected() is True


class TestMDNSDiscovery:
    def test_discover_bridge_host_prefers_ipv4(self):
        mock_info = MagicMock()
        mock_info.parsed_addresses.side_effect = (
            lambda version=None: ["192.168.2.88"] if version == lutron.zeroconf.IPVersion.V4Only else ["fe80::1", "192.168.2.88"]
        )
        mock_info.server = "lutron-01f046fa.local."

        mock_zc = MagicMock()
        mock_zc.get_service_info.return_value = mock_info

        def fake_browser(zc, service_type, listener):
            assert service_type == "_lutron._tcp.local."
            listener.add_service(zc, service_type, "Lutron-01f046fa._lutron._tcp.local.")
            return MagicMock()

        with patch("lutron.zeroconf.Zeroconf", return_value=mock_zc), \
             patch("lutron.zeroconf.ServiceBrowser", side_effect=fake_browser):
            host = lutron.discover_bridge_host(timeout=0.1)

        assert host == "192.168.2.88"
        mock_zc.close.assert_called_once()

    def test_discover_bridge_host_falls_back_to_local_hostname(self):
        mock_info = MagicMock()
        mock_info.parsed_addresses.return_value = []
        mock_info.server = "lutron-01f046fa.local."

        mock_zc = MagicMock()
        mock_zc.get_service_info.return_value = mock_info

        def fake_browser(zc, service_type, listener):
            listener.add_service(zc, service_type, "Lutron-01f046fa._lutron._tcp.local.")
            return MagicMock()

        with patch("lutron.zeroconf.Zeroconf", return_value=mock_zc), \
             patch("lutron.zeroconf.ServiceBrowser", side_effect=fake_browser):
            host = lutron.discover_bridge_host(timeout=0.1)

        assert host == "lutron-01f046fa.local"
        mock_zc.close.assert_called_once()

    def test_discover_bridge_host_returns_none_when_none_found(self):
        mock_zc = MagicMock()
        with patch("lutron.zeroconf.Zeroconf", return_value=mock_zc), \
             patch("lutron.zeroconf.ServiceBrowser", return_value=MagicMock()):
            host = lutron.discover_bridge_host(timeout=0.01)

        assert host is None
        mock_zc.close.assert_called_once()

    def test_resolve_uses_configured_host_when_reachable(self):
        with patch.object(lutron, "LUTRON_BRIDGE_IP", "192.168.2.50"), \
             patch("lutron._is_bridge_reachable", return_value=True) as mock_reach, \
             patch("lutron.discover_bridge_host") as mock_discover:
            assert lutron._resolve_bridge_host() == "192.168.2.50"
            mock_reach.assert_called_once_with("192.168.2.50")
            mock_discover.assert_not_called()

    def test_resolve_falls_back_to_mdns_when_configured_ip_unreachable(self):
        def reach_side_effect(host: str) -> bool:
            return host == "192.168.2.88"

        with patch.object(lutron, "LUTRON_BRIDGE_IP", "192.168.2.44"), \
             patch("lutron._is_bridge_reachable", side_effect=reach_side_effect), \
             patch("lutron.discover_bridge_host", return_value="192.168.2.88") as mock_discover:
            assert lutron._resolve_bridge_host() == "192.168.2.88"
            mock_discover.assert_called_once()

    def test_resolve_discovers_via_mdns_when_ip_blank(self):
        with patch.object(lutron, "LUTRON_BRIDGE_IP", ""), \
             patch("lutron._is_bridge_reachable", return_value=True), \
             patch("lutron.discover_bridge_host", return_value="192.168.2.88") as mock_discover:
            assert lutron._resolve_bridge_host() == "192.168.2.88"
            mock_discover.assert_called_once()


class TestLogSpamFilter:
    def test_throttles_smartbridge_reconnect_warnings_and_passes_errors(self):
        lutron._install_pylutron_log_filter()
        sb_logger = py_logging.getLogger("pylutron_caseta.smartbridge")
        captured: list[py_logging.LogRecord] = []

        class _ListHandler(py_logging.Handler):
            def emit(self, record: py_logging.LogRecord) -> None:
                captured.append(record)

        handler = _ListHandler()
        root_logger = py_logging.getLogger()
        root_logger.addHandler(handler)
        prev_level = sb_logger.level
        sb_logger.setLevel(py_logging.WARNING)
        try:
            with patch("lutron.time.monotonic", side_effect=[100.0, 102.0, 104.0, 405.0]):
                sb_logger.warning("Reconnecting after error: %s", "[Errno 113]")
                sb_logger.warning("Reconnecting after error: %s", "[Errno 113]")
                sb_logger.warning("Reconnecting after error: %s", "[Errno 113]")
                sb_logger.error("Fatal bridge error")
                sb_logger.warning("Reconnecting after error: %s", "[Errno 113]")
        finally:
            root_logger.removeHandler(handler)
            sb_logger.setLevel(prev_level)

        messages = [r.getMessage() for r in captured]
        assert len(messages) == 3
        assert messages[0] == "Reconnecting after error: [Errno 113]"
        assert messages[1] == "Fatal bridge error"
        assert "(suppressed 2 similar warnings)" in messages[2]


class TestLifecycleRecovery:
    def test_lifecycle_rediscovers_after_prolonged_disconnect(self):
        mock_bridge_1 = MagicMock()
        mock_bridge_1.connect = AsyncMock()
        mock_bridge_1.close = AsyncMock()
        mock_bridge_1.get_devices.return_value = {}
        mock_bridge_1.get_scenes.return_value = {}

        mock_bridge_2 = MagicMock()
        mock_bridge_2.connect = AsyncMock()
        mock_bridge_2.close = AsyncMock()
        mock_bridge_2.get_devices.return_value = {}
        mock_bridge_2.get_scenes.return_value = {}

        created_hosts: list[str] = []

        def fake_create_tls(**kwargs):
            created_hosts.append(kwargs["hostname"])
            if len(created_hosts) == 1:
                return mock_bridge_1
            return mock_bridge_2

        hosts = iter(["192.168.2.44", "192.168.2.88"])

        async def fake_sleep(_delay: float) -> None:
            if len(created_hosts) == 1:
                # Simulate bridge disconnecting after first connection
                lutron._is_connected = False
            elif len(created_hosts) >= 2:
                # Stop loop once reconnected to new IP
                lutron._stopping = True

        with patch("lutron.is_configured", return_value=True), \
             patch("lutron._resolve_bridge_host", side_effect=lambda: next(hosts)), \
             patch.object(lutron.Smartbridge, "create_tls", side_effect=fake_create_tls), \
             patch.object(lutron, "DISCONNECT_REDISCOVERY_SECONDS", 0.0), \
             patch("lutron.asyncio.sleep", side_effect=fake_sleep):
            asyncio.run(lutron._bridge_lifecycle_task())

        assert created_hosts == ["192.168.2.44", "192.168.2.88"]
        mock_bridge_1.close.assert_awaited()


# ---------------------------------------------------------------------------
# Cache & Device Parsing Tests
# ---------------------------------------------------------------------------

class TestCacheRefresh:
    def test_refresh_cache_filters_controllable_devices(self):
        mock_bridge = MagicMock()
        mock_bridge.get_devices.return_value = {
            "1": {"name": "Smart_Bridge", "type": "SmartBridge", "current_state": -1},
            "2": {"name": "Hallway_Pico", "type": "Pico3ButtonRaiseLower", "current_state": -1},
            "3": {"name": "Front_Porch", "type": "WallDimmer", "current_state": 100},
            "4": {"name": "Backyard_Flood", "type": "WallSwitch", "current_state": 0},
        }
        mock_bridge.get_scenes.return_value = {
            "10": {"name": "Goodnight"},
        }
        lutron._bridge = mock_bridge
        lutron._refresh_cache_from_bridge()

        devices = lutron.get_devices()
        scenes = lutron.get_scenes()

        assert len(devices) == 2
        # Alphabetical sort: Backyard Flood before Front Porch
        assert devices[0]["name"] == "Backyard Flood"
        assert devices[0]["is_dimmable"] is False
        assert devices[1]["name"] == "Front Porch"
        assert devices[1]["is_dimmable"] is True
        assert devices[1]["level"] == 100

        assert len(scenes) == 1
        assert scenes[0]["name"] == "Goodnight"


# ---------------------------------------------------------------------------
# Device Control Coroutines & Thread-Safe Methods Tests
# ---------------------------------------------------------------------------

class TestDeviceControl:
    def test_async_set_device_level_turn_off(self):
        mock_bridge = MagicMock()
        mock_bridge.turn_off = AsyncMock()
        mock_bridge.set_value = AsyncMock()
        mock_bridge.get_devices.return_value = {}
        mock_bridge.get_scenes.return_value = {}
        lutron._bridge = mock_bridge

        result = asyncio.run(lutron._async_set_device_level("2", 0))
        assert result is True
        mock_bridge.turn_off.assert_awaited_once_with("2")

    def test_async_set_device_level_positive(self):
        mock_bridge = MagicMock()
        mock_bridge.turn_off = AsyncMock()
        mock_bridge.set_value = AsyncMock()
        mock_bridge.get_devices.return_value = {}
        mock_bridge.get_scenes.return_value = {}
        lutron._bridge = mock_bridge

        result = asyncio.run(lutron._async_set_device_level("2", 80))
        assert result is True
        mock_bridge.set_value.assert_awaited_once_with("2", 80)

    def test_async_turn_all_off(self):
        mock_bridge = MagicMock()
        mock_bridge.turn_off = AsyncMock()
        mock_bridge.get_devices.return_value = {
            "2": {"type": "WallDimmer", "current_state": 50},
            "3": {"type": "WallSwitch", "current_state": 0},
            "4": {"type": "WallDimmer", "current_state": 100},
        }
        mock_bridge.get_scenes.return_value = {}
        lutron._bridge = mock_bridge

        result = asyncio.run(lutron._async_turn_all_off())
        assert result is True
        # Only devices 2 and 4 were ON
        assert mock_bridge.turn_off.await_count == 2
        mock_bridge.turn_off.assert_any_await("2")
        mock_bridge.turn_off.assert_any_await("4")

    def test_async_activate_scene(self):
        mock_bridge = MagicMock()
        mock_bridge.activate_scene = AsyncMock()
        mock_bridge.get_devices.return_value = {}
        mock_bridge.get_scenes.return_value = {}
        lutron._bridge = mock_bridge

        result = asyncio.run(lutron._async_activate_scene("55"))
        assert result is True
        mock_bridge.activate_scene.assert_awaited_once_with("55")

    def test_async_flash_lights_restores_state(self):
        mock_bridge = MagicMock()
        mock_bridge.set_value = AsyncMock()
        mock_bridge.turn_off = AsyncMock()
        mock_bridge.get_devices.return_value = {
            "2": {"type": "WallDimmer", "current_state": 40},
            "3": {"type": "WallDimmer", "current_state": 0},
        }
        mock_bridge.get_scenes.return_value = {}
        lutron._bridge = mock_bridge

        asyncio.run(lutron._async_flash_lights(["2", "3"], count=2, delay_seconds=0.01))

        # Device 2 had original level 40 -> restored with set_value("2", 40)
        # Device 3 had original level 0 -> restored with turn_off("3")
        mock_bridge.set_value.assert_any_await("2", 40)
        mock_bridge.turn_off.assert_any_await("3")


# ---------------------------------------------------------------------------
# Flask API Routes Tests
# ---------------------------------------------------------------------------

class TestLutronRoutes:
    def test_api_lutron_state(self):
        with server.flaskapp.test_client() as client:
            with patch("lutron.is_configured", return_value=True), \
                 patch("lutron.is_connected", return_value=True), \
                 patch("lutron.get_devices", return_value=[{"id": "1", "name": "Porch"}]), \
                 patch("lutron.get_scenes", return_value=[{"id": "2", "name": "Welcome"}]):
                resp = client.get("/api/lutron/state")
                assert resp.status_code == 200
                data = resp.get_json()
                assert data["configured"] is True
                assert data["connected"] is True
                assert len(data["devices"]) == 1
                assert len(data["scenes"]) == 1

    def test_api_lutron_set_device(self):
        with server.flaskapp.test_client() as client:
            with patch("lutron.set_device_level", return_value=True) as mock_set:
                resp = client.post("/api/lutron/set", json={"device_id": "2", "level": 75})
                assert resp.status_code == 200
                assert resp.get_json()["ok"] is True
                mock_set.assert_called_once_with("2", 75)

    def test_api_lutron_set_all_off(self):
        with server.flaskapp.test_client() as client:
            with patch("lutron.turn_all_off", return_value=True) as mock_turn_off:
                resp = client.post("/api/lutron/set", json={"action": "all_off"})
                assert resp.status_code == 200
                assert resp.get_json()["ok"] is True
                mock_turn_off.assert_called_once()

    def test_api_lutron_set_missing_device_id(self):
        with server.flaskapp.test_client() as client:
            resp = client.post("/api/lutron/set", json={"level": 50})
            assert resp.status_code == 400

    def test_api_lutron_scene(self):
        with server.flaskapp.test_client() as client:
            with patch("lutron.activate_scene", return_value=True) as mock_scene:
                resp = client.post("/api/lutron/scene", json={"scene_id": "99"})
                assert resp.status_code == 200
                assert resp.get_json()["ok"] is True
                mock_scene.assert_called_once_with("99")

    def test_dinner_bell_triggers_light_flash(self):
        with server.flaskapp.test_client() as client:
            with patch("announcements.send_dinner_bell", return_value=(1, 1)), \
                 patch("lutron.flash_lights_for_dinner_bell") as mock_flash:
                resp = client.post("/api/dinner-bell")
                assert resp.status_code == 200
                mock_flash.assert_called_once()
