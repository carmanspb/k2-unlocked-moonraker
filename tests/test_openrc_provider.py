import asyncio
import configparser
import json
import socket
import threading
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from moonraker.common import RequestType
from moonraker.components.machine import OpenRCProvider


def call_provider(tmp_path, response, method="service.get", action=None, params=None):
    path = str(tmp_path / "service.sock")
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(path)
    listener.listen(1)
    request = {}

    def serve():
        with listener:
            conn, _ = listener.accept()
            with conn:
                data = b""
                while not data.endswith(b"\n"):
                    data += conn.recv(4096)
                request.update(json.loads(data))
                conn.sendall(response)

    thread = threading.Thread(target=serve)
    thread.start()
    provider = object.__new__(OpenRCProvider)
    provider.socket_path = path
    provider.server = Mock(error=lambda message, status=400: RuntimeError(message))
    try:
        if params is None:
            result = provider._call_service_api(method, "k2-camera", action)
        else:
            result = provider._call_system_api(method, params, "accepted")
    finally:
        thread.join(timeout=2)
    return result, request


def test_openrc_get_uses_scoped_service_request(tmp_path):
    result, request = call_provider(
        tmp_path, b'{"result":{"running":true,"enabled":true}}\n'
    )
    assert result["running"] is True
    assert request == {
        "version": 1, "method": "service.get", "params": {"id": "k2-camera"}
    }


def test_openrc_action_sends_action(tmp_path):
    _, request = call_provider(tmp_path, b'{"result":{"running":false}}\n',
                               "service.set", "stop")
    assert request["params"] == {"id": "k2-camera", "action": "stop"}


def test_openrc_rejects_service_error(tmp_path):
    with pytest.raises(RuntimeError, match="not allowed"):
        call_provider(tmp_path, b'{"error":{"message":"not allowed"}}\n')


def test_openrc_rejects_invalid_response(tmp_path):
    with pytest.raises(RuntimeError, match="Invalid OpenRC"):
        call_provider(tmp_path, b'{"result":{"running":"yes"}}\n')


@pytest.mark.parametrize("enabled", [None, False, True])
@pytest.mark.parametrize("feature", [None, "bed_debris", "failed_print", "no_extrusion"])
def test_openrc_feature_state_uses_scoped_socket(monkeypatch, enabled, feature):
    monkeypatch.setattr(Path, "is_file", lambda path: path == Path("/etc/init.d/k2-timelapse"))
    provider = object.__new__(OpenRCProvider)
    provider.available_services = {"k2-print-watch": {}}
    provider.server = Mock()
    run_in_thread = AsyncMock(return_value={"enabled": enabled is True})
    provider.server.get_event_loop.return_value.run_in_thread = run_in_thread
    request = Mock()
    request.get_request_type.return_value = RequestType.GET if enabled is None else RequestType.POST
    request.get_boolean.return_value = enabled
    request.get_str.return_value = feature

    if feature is None:
        handler = provider._handle_timelapse_state
        name, params = "timelapse", {}
    else:
        handler = provider._handle_print_watch_state
        name, params = "print_watch", {"feature": feature}
    if enabled is not None:
        params["enabled"] = enabled
    assert asyncio.run(handler(request)) == {"enabled": enabled is True}
    method = name + (".get" if enabled is None else ".set")
    run_in_thread.assert_awaited_once_with(provider._call_system_api, method, params, "enabled")


@pytest.mark.parametrize("missing", [None, "k2-creality-bridge", "k2-print-watch", "k2-hardware-bus"])
def test_openrc_shows_installed_services_without_boot_links(monkeypatch, missing):
    packaged = configparser.ConfigParser(strict=False)
    packaged.read(Path(__file__).parents[1] / "packaging" / "moonraker.conf")
    names = packaged["machine"]["openrc_services"].split()
    expected = {"k2-camera", "k2-creality-bridge", "k2-hardware-bus", "k2-klipper",
                "k2-moonraker", "k2-print-watch"}
    server = Mock()
    config = Mock()
    config.get_server.return_value = server
    config.getchoice.return_value = "poweroff"
    config.getlist.return_value = names
    config.get.return_value = "/tmp/service.sock"
    provider = OpenRCProvider(config)

    def installed(path):
        return path.parent == Path("/etc/init.d") and path.name != missing

    monkeypatch.setattr(Path, "is_file", installed)
    monkeypatch.setattr(Path, "exists", lambda path: False)
    provider._update_service_status = AsyncMock()
    asyncio.run(provider.initialize())
    assert set(provider.available_services) == expected - {missing}


def test_openrc_reports_k2_instance_names():
    provider = object.__new__(OpenRCProvider)
    for service in ("klipper", "moonraker"):
        info = asyncio.run(provider.extract_service_info(service, 123))
        assert info["unit_name"] == "k2-" + service
        assert info["is_default"] is False


@pytest.mark.parametrize("action,method,params", [
    ("reboot", "system.reboot", {"confirm": True}),
    ("poweroff", "system.shutdown", {"confirm": True, "action": "poweroff"}),
    ("halt", "system.shutdown", {"confirm": True, "action": "halt"}),
])
def test_openrc_host_control_uses_system_socket(action, method, params):
    provider = object.__new__(OpenRCProvider)
    provider.shutdown_action = action
    provider.server = Mock()
    run_in_thread = AsyncMock(return_value={"accepted": True})
    provider.server.get_event_loop.return_value.run_in_thread = run_in_thread
    handler = provider.reboot if action == "reboot" else provider.shutdown
    asyncio.run(handler())
    run_in_thread.assert_awaited_once_with(
        provider._call_system_api, method, params, "accepted"
    )


@pytest.mark.parametrize("response", [{"accepted": False}, RuntimeError("printer busy")])
def test_openrc_host_control_reports_failure(response):
    provider = object.__new__(OpenRCProvider)
    provider.server = Mock(error=lambda message: RuntimeError(message))
    run_in_thread = AsyncMock()
    if isinstance(response, Exception):
        run_in_thread.side_effect = response
    else:
        run_in_thread.return_value = response
    provider.server.get_event_loop.return_value.run_in_thread = run_in_thread
    with pytest.raises(RuntimeError):
        asyncio.run(provider.reboot())


@pytest.mark.parametrize("method", ["system.reboot", "system.shutdown"])
def test_openrc_host_control_wire_request(tmp_path, method):
    result, request = call_provider(
        tmp_path, b'{"result":{"accepted":true}}\n', method, params={"confirm": True}
    )
    assert result == {"accepted": True}
    assert request == {"version": 1, "method": method, "params": {"confirm": True}}

def test_hardware_bus_restart_uses_machine_endpoint_and_scoped_socket(tmp_path):
    from moonraker.components.machine import Machine
    path = str(tmp_path / "service.sock")
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(path)
    listener.listen(1)
    listener.settimeout(2)
    received = {}

    def serve():
        with listener:
            conn, _ = listener.accept()
            with conn, conn.makefile("rb") as stream:
                received.update(json.loads(stream.readline()))
                conn.sendall(b'{"result":{"running":true,"enabled":false}}\n')

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    provider = object.__new__(OpenRCProvider)
    provider.socket_path = path
    provider.available_services = {"k2-hardware-bus": {}}
    provider.server = Mock(error=lambda message, status=400: RuntimeError(message))
    provider.server.get_event_loop.return_value.run_in_thread = AsyncMock(
        side_effect=lambda f, *args: f(*args))
    provider._update_service_status = AsyncMock()
    machine = object.__new__(Machine)
    machine.moonraker_service_info = {"unit_name": "k2-moonraker"}
    machine.sys_provider = provider
    machine.server = provider.server
    request = Mock()
    request.get_str.return_value = "k2-hardware-bus"
    request.get_endpoint.return_value = "/machine/services/restart"
    try:
        assert asyncio.run(machine._handle_service_request(request)) == "ok"
    finally:
        thread.join(timeout=2)
    assert received == {
        "version": 1, "method": "service.set",
        "params": {"id": "k2-hardware-bus", "action": "restart"},
    }
    provider._update_service_status.assert_awaited_once_with(0)
