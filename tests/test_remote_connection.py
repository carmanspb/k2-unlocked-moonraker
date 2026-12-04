from unittest.mock import AsyncMock, Mock, call

import pytest

from moonraker.common import BaseRemoteConnection


@pytest.mark.asyncio
@pytest.mark.parametrize("closed", [False, True])
async def test_outgoing_queue_flush(closed):
    connection = BaseRemoteConnection()
    connection.on_create(Mock())
    connection.write_to_socket = AsyncMock()
    messages = [b"first", "second", b"third"]
    for message in messages:
        connection.queue_message(message)
    connection.is_closed = closed

    connection.eventloop.register_callback.assert_called_once_with(
        connection._write_messages
    )
    await connection._write_messages()

    assert connection.write_to_socket.await_args_list == (
        [] if closed else [call(message) for message in messages]
    )
    assert not connection.message_buf
    assert not connection.queue_busy
