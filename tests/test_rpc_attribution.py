import logging
from unittest.mock import Mock

import pytest

from moonraker.common import BaseRemoteConnection, JsonRPC, TransportType


@pytest.mark.asyncio
async def test_missing_method_client_context(caplog):
    rpc = JsonRPC(Mock(is_verbose_enabled=lambda: False))
    conn = Mock(spec=BaseRemoteConnection)
    conn.transport_type = TransportType.WEBSOCKET
    conn.client_data = {"name": "fluidd\nnext"}
    conn.uid = 42
    request = {"jsonrpc": "2.0", "id": 7, "method": "printer.objects.list",
               "params": {"token": "private-value"}}
    with caplog.at_level(logging.INFO):
        response = await rpc.process_object(request, conn)
    assert response == {"jsonrpc": "2.0", "id": 7, "error": {
        "code": -32601, "message": "Method not found"}}
    assert r"Client: 'fluidd\nnext', Connection: 42" in caplog.text
    assert "private-value" not in caplog.text
