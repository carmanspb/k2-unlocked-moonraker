"""Check the native recording library."""
import configparser
from pathlib import Path

import pytest


def test_packaged_config_has_no_recorder():
    root = Path(__file__).resolve().parents[1]
    config = configparser.ConfigParser()
    config.read(root / "packaging/moonraker.conf")
    assert "file_manager" in config
    assert "timelapse" not in config
    assert not (root / "moonraker/components/timelapse.py").exists()


@pytest.mark.asyncio
async def test_shared_library(base_server, path_args):
    server = base_server
    path = path_args["temp_path"]
    target = path / "recordings"
    target.mkdir()
    (path / "timelapse").symlink_to(target)
    database = server.load_component(server.config, "database")
    manager = server.load_component(server.config, "file_manager")
    try:
        assert Path(manager.get_directory("timelapse")).samefile(target)
        assert "timelapse" in manager.full_access_roots
        assert "timelapse_frames" not in manager.file_paths
    finally:
        manager.close()
        await database.close()
