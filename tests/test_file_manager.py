from unittest.mock import Mock

import pytest

from moonraker.components.file_manager.file_manager import FileManager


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
