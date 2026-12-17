"""Check that the packaged time-lapse component exposes the touchscreen API."""

import configparser
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from moonraker.components import timelapse


class TimelapseComponentContractTests(unittest.TestCase):
    def test_default_config_registers_recordings_and_settings(self):
        config_path = Path(__file__).resolve().parents[1] / "packaging/moonraker.conf"
        defaults = configparser.ConfigParser()
        defaults.read(config_path)
        self.assertIn("timelapse", defaults)
        values = defaults["timelapse"]
        self.assertEqual(values["mode"], "hyperlapse")

        with tempfile.TemporaryDirectory() as directory:
            config = mock.Mock()
            server = config.get_server.return_value
            database = mock.Mock()
            database.get_item.side_effect = lambda _ns, _key, default: default
            files = mock.Mock()
            server.lookup_component.side_effect = {
                "klippy_apis": mock.Mock(),
                "database": database,
                "file_manager": files,
            }.get
            settings = dict(values)
            settings["output_path"] = str(Path(directory) / "recordings")
            settings["frame_path"] = str(Path(directory) / "frames")
            config.get.side_effect = lambda key, default=None: settings.get(key, default)
            config.getboolean.side_effect = lambda key, default=False: default
            config.get_options.return_value = settings.keys()

            component = timelapse.load_component(config)

            self.assertEqual(component.config["mode"], "hyperlapse")
            root, path = files.register_directory.call_args_list[0].args
            self.assertEqual(root, "timelapse")
            self.assertEqual(Path(path), Path(directory) / "recordings")
            self.assertTrue(files.register_directory.call_args_list[0].kwargs["full_access"])
            self.assertTrue((Path(directory) / "frames").is_dir())
            server.register_endpoint.assert_any_call(
                "/machine/timelapse/settings", ["GET", "POST"], component.webrequest_settings
            )


if __name__ == "__main__":
    unittest.main()
