from unittest.mock import AsyncMock, Mock

import pytest

from moonraker.components.announcements import Announcements


@pytest.mark.asyncio
@pytest.mark.parametrize("opt_in", [False, True])
async def test_remote_announcements_require_opt_in(opt_in):
    config = Mock()
    options = {"enable_moonlight": True} if opt_in else {}
    config.getboolean.side_effect = options.get
    config.getlist.return_value = []
    client = config.get_server().lookup_component("http_client")
    client.get = AsyncMock(return_value=Mock(status_code=304))
    client.get.return_value.has_error.return_value = False

    announcements = Announcements(config)
    await announcements._handle_update_timer(0)

    if opt_in:
        assert client.get.await_count == 2
    else:
        client.get.assert_not_called()
