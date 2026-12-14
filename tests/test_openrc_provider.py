import asyncio
import json
import socket
import threading
from unittest.mock import AsyncMock, Mock

import pytest

from moonraker.components.machine import OpenRCProvider


def call_provider(tmp_path, response, method="service.get", action=None):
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
    provider.server = Mock(error=RuntimeError)
    try:
        result = provider._call_service_api(method, "k2-camera", action)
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


def test_openrc_shows_optional_bridge_only_when_enabled(monkeypatch):
    names = ["k2-camera", "k2-creality-bridge", "k2-klipper", "k2-moonraker"]
    server = Mock()
    config = Mock()
    config.get_server.return_value = server
    config.getchoice.return_value = "poweroff"
    config.getlist.return_value = names
    config.get.return_value = "/tmp/service.sock"
    provider = OpenRCProvider(config)

    def exists(path):
        return str(path) != "/etc/runlevels/default/k2-creality-bridge"

    monkeypatch.setattr("pathlib.Path.is_file", lambda path: True)
    monkeypatch.setattr("pathlib.Path.exists", exists)
    provider._update_service_status = AsyncMock()

    async def initialize():
        await provider.initialize()

    # The status callback registration is independent of service discovery.
    asyncio.run(initialize())
    assert set(provider.available_services) == set(names) - {"k2-creality-bridge"}
    monkeypatch.setattr("pathlib.Path.exists", lambda path: True)
    asyncio.run(initialize())
    assert set(provider.available_services) == set(names)


def test_openrc_reports_k2_instance_names():
    provider = object.__new__(OpenRCProvider)
    for service in ("klipper", "moonraker"):
        info = asyncio.run(provider.extract_service_info(service, 123))
        assert info["unit_name"] == "k2-" + service
        assert info["is_default"] is False
