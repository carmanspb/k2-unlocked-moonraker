import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from moonraker.components.file_manager.file_manager import FileManager, MetadataStorage


@pytest.mark.parametrize("enabled", [False, True])
def test_update_klipper_reference_roots(tmp_path, monkeypatch, enabled):
    manager = FileManager.__new__(FileManager)
    manager.enable_klipper_reference_roots = enabled
    manager.fixed_path_args = {}
    manager.check_klipper_path = False
    manager.reserved_paths = {}
    manager.server = Mock()
    manager.server.get_klippy_info.return_value = {"klipper_path": str(tmp_path)}
    reserve = Mock()
    register = Mock()
    monkeypatch.setattr(manager, "add_reserved_path", reserve)
    monkeypatch.setattr(manager, "register_directory", register)

    manager._update_fixed_paths()

    reserve.assert_called_once_with("klipper", str(tmp_path))
    assert [call.args for call in register.call_args_list] == (
        [("config_examples", str(tmp_path / "config")),
         ("docs", str(tmp_path / "docs"))] if enabled else []
    )
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_metadata_worker_discards_cached_request_and_continues():
    storage = MetadataStorage.__new__(MetadataStorage)
    cached = "cached.gcode"
    pending = "pending.gcode"
    path_info = {"size": 100, "modified": 1}
    cached_done, pending_done = asyncio.Event(), asyncio.Event()
    storage.pending_requests = {
        cached: (path_info, cached_done),
        pending: (path_info, pending_done),
    }
    storage.busy = True
    storage.server = Mock()
    storage.server.send_event = AsyncMock()
    storage._run_extract_metadata = AsyncMock()
    # Fail on a repeated lookup instead of letting a regression spin forever.
    storage._has_valid_data = Mock(side_effect=[True, False])

    await storage._process_metadata_update()

    storage._run_extract_metadata.assert_awaited_once_with(pending, None)
    storage.server.send_event.assert_awaited_once_with(
        "file_manager:metadata_processed", pending
    )
    assert cached_done.is_set() and pending_done.is_set()
    assert not storage.pending_requests
    assert not storage.busy
