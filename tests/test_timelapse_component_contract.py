"""Check that the packaged time-lapse component exposes the touchscreen API."""

import configparser
import asyncio
import shlex
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from zipfile import ZipFile

from moonraker.components import timelapse


class TimelapseComponentContractTests(unittest.TestCase):
    def make_component(self, directory):
        config_path = Path(__file__).resolve().parents[1] / "packaging/moonraker.conf"
        defaults = configparser.ConfigParser()
        defaults.read(config_path)
        self.assertIn("timelapse", defaults)
        values = defaults["timelapse"]
        self.assertEqual(values["mode"], "hyperlapse")
        config = mock.Mock()
        server = config.get_server.return_value
        database = mock.Mock()
        database.get_item.side_effect = lambda _ns, _key, default: default
        files = mock.Mock()
        shell = mock.Mock()
        klippy = mock.Mock()
        klippy.query_objects = mock.AsyncMock(return_value={})
        server.lookup_component.side_effect = {
            "klippy_apis": klippy,
            "database": database,
            "file_manager": files,
            "shell_command": shell,
        }.get
        settings = dict(values)
        settings["output_path"] = str(Path(directory) / "recordings")
        settings["frame_path"] = str(Path(directory) / "frames")
        config.get.side_effect = lambda key, default=None: settings.get(key, default)
        config.getboolean.side_effect = lambda key, default=False: default
        config.get_options.return_value = settings.keys()
        return timelapse.load_component(config), server, database, files, shell, klippy

    def test_default_config_registers_recordings_and_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            component, server, _, files, _, _ = self.make_component(directory)
            self.assertEqual(component.config["mode"], "hyperlapse")
            root, path = files.register_directory.call_args_list[0].args
            self.assertEqual(root, "timelapse")
            self.assertEqual(Path(path), Path(directory) / "recordings")
            self.assertTrue(
                files.register_directory.call_args_list[0].kwargs["full_access"]
            )
            self.assertTrue((Path(directory) / "frames").is_dir())
            server.register_endpoint.assert_any_call(
                "/machine/timelapse/settings", ["GET", "POST"],
                component.webrequest_settings
            )

    def test_snapshot_url_post_cannot_replace_the_configured_camera(self):
        with tempfile.TemporaryDirectory() as directory:
            component, _, database, _, _, _ = self.make_component(directory)
            original = component.config["snapshoturl"]
            request = mock.Mock()
            request.get_action.return_value = "POST"
            request.get_args.return_value = {"snapshoturl": "http://other-camera"}
            result = asyncio.run(component.webrequest_settings(request))
            self.assertEqual(result["snapshoturl"], original)
            database.insert_item.assert_not_called()

    def simulate_encoder(self, shell):
        async def encode(**kwargs):
            args = shlex.split(shell.build_shell_command.call_args.args[0])
            Path(args[-2]).write_bytes(b"video")
            return True

        shell.build_shell_command.return_value.run = encode

    def test_failed_move_reports_error_and_keeps_encoded_video(self):
        with tempfile.TemporaryDirectory() as directory:
            component, server, _, _, shell, klippy = self.make_component(directory)
            component.ffmpeg_installed = True
            component.getWebcamConfig = mock.AsyncMock()
            component.config["previewimage"] = True
            Path(component.temp_dir, "frame000001.jpg").write_bytes(b"frame")
            klippy.query_objects = mock.AsyncMock(return_value={})
            self.simulate_encoder(shell)
            with mock.patch.object(timelapse.shutil, "move", side_effect=OSError("full")):
                result = asyncio.run(component.render())
            self.assertEqual(result["status"], "error")
            self.assertNotIn("filename", result)
            self.assertNotIn("previewimage", result)
            self.assertEqual(server.send_event.call_args.args[-1], result)
            self.assertEqual(next(Path(component.temp_dir).glob("*.mp4")).read_bytes(),
                             b"video")
            self.assertFalse(list(Path(component.out_dir).iterdir()))
            self.assertFalse(component.renderisrunning)

    def test_render_quotes_filename_and_releases_running_state(self):
        with tempfile.TemporaryDirectory() as directory:
            component, _, _, _, shell, klippy = self.make_component(directory)
            component.getWebcamConfig = mock.AsyncMock()
            component.ffmpeg_installed = True
            component.config.update(duplicatelastframe=0, previewimage=False)
            Path(component.temp_dir, "frame000001.jpg").write_bytes(b"frame")
            klippy.query_objects = mock.AsyncMock(return_value={
                "print_stats": {"filename": "Bob's part.gcode"}
            })
            self.simulate_encoder(shell)
            result = asyncio.run(component.render())
            command = shell.build_shell_command.call_args.args[0]
            self.assertIn("Bob's part.gcode", shlex.split(command)[-2])
            self.assertEqual(result["status"], "success")
            self.assertFalse(component.renderisrunning)

    def test_new_print_waits_for_prior_render_before_clearing_frames(self):
        with tempfile.TemporaryDirectory() as directory:
            component, _, _, _, _, _ = self.make_component(directory)
            component.renderisrunning = True
            component.cleanup = mock.Mock()

            async def check():
                with mock.patch.object(timelapse.IOLoop, "current"):
                    task = asyncio.create_task(
                        component.handle_gcode_response("File selected")
                    )
                    await asyncio.sleep(0)
                    component.cleanup.assert_not_called()
                    component.renderisrunning = False
                    await asyncio.wait_for(task, timeout=1)

            asyncio.run(check())
            component.cleanup.assert_called_once()

    def test_completed_print_does_not_restart_after_prior_render(self):
        with tempfile.TemporaryDirectory() as directory:
            component, _, _, _, _, _ = self.make_component(directory)
            component.renderisrunning = True
            component.cleanup = mock.Mock()

            async def check():
                with mock.patch.object(timelapse.IOLoop, "current"):
                    task = asyncio.create_task(
                        component.handle_gcode_response("File selected")
                    )
                    await asyncio.sleep(0)
                    await component.handle_gcode_response("Done printing file")
                    component.renderisrunning = False
                    await asyncio.wait_for(task, timeout=1)

            asyncio.run(check())
            component.cleanup.assert_not_called()
            self.assertFalse(component.printing)

    def test_print_error_stops_hyperlapse_and_invalidates_waiting_start(self):
        with tempfile.TemporaryDirectory() as directory:
            component, _, _, _, _, klippy = self.make_component(directory)
            component.printing = component.hyperlapserunning = True
            component.renderisrunning = True
            component.cleanup = mock.Mock()
            klippy.run_gcode = mock.AsyncMock()

            async def check():
                start = asyncio.create_task(component.handle_gcode_response(
                    "File selected"
                ))
                await asyncio.sleep(0)
                await component.handle_status_update({"print_stats": {"state": "error"}})
                component.renderisrunning = False
                await asyncio.wait_for(start, 1)
                await asyncio.sleep(0)

            asyncio.run(check())
            component.cleanup.assert_not_called()
            self.assertFalse(component.printing)
            self.assertFalse(component.hyperlapserunning)
            klippy.run_gcode.assert_awaited_once_with("HYPERLAPSE ACTION=STOP")

    def test_frame_capture_quotes_path_and_snapshot_url(self):
        with tempfile.TemporaryDirectory(prefix="Bob's frames ") as directory:
            component, _, _, _, shell, _ = self.make_component(directory)
            component.getWebcamConfig = mock.AsyncMock()
            component.config["snapshoturl"] = "http://camera/frame?name=Bob's part"
            shell.build_shell_command.return_value.run = mock.AsyncMock(
                return_value=True
            )
            result = asyncio.run(component.newframe())
            command = shlex.split(shell.build_shell_command.call_args.args[0])
            self.assertEqual(
                command[-1], str(Path(component.temp_dir) / "frame000001.jpg")
            )
            self.assertEqual(command[-3], component.config["snapshoturl"])
            self.assertEqual(result, None)

    def test_render_waits_for_scheduled_and_downloading_frame(self):
        with tempfile.TemporaryDirectory() as directory:
            component, _, _, _, shell, klippy = self.make_component(directory)
            component.getWebcamConfig = mock.AsyncMock()
            component.ffmpeg_installed = True
            component.config.update(enabled=True, previewimage=False)
            klippy.query_objects = mock.AsyncMock(return_value={})
            frames = Path(component.temp_dir)
            callbacks = []

            async def check():
                downloading = asyncio.Event()
                finish = asyncio.Event()

                async def download(**kwargs):
                    frame = frames / "frame000001.jpg"
                    frame.write_bytes(b"partial")
                    downloading.set()
                    await finish.wait()
                    frame.write_bytes(b"complete")
                    return True

                async def encode(**kwargs):
                    args = shlex.split(shell.build_shell_command.call_args.args[0])
                    Path(args[-2]).write_bytes(b"video")
                    saved = await component.saveFramesZip()
                    with ZipFile(Path(component.out_dir, saved["zipfile"])) as archive:
                        self.assertEqual(archive.namelist(), ["frame000001.jpg"])
                    self.assertEqual(
                        (frames / "frame000006.jpg").read_bytes(), b"complete"
                    )
                    return True

                shell.build_shell_command.side_effect = [
                    mock.Mock(run=download), mock.Mock(run=encode)
                ]
                with mock.patch.object(timelapse.IOLoop, "current") as loop:
                    loop.return_value.call_later.side_effect = (
                        lambda delay, callback: callbacks.append(callback)
                    )
                    component.call_newframe(hyperlapse=True)
                render = asyncio.create_task(component.render())
                await asyncio.sleep(0)
                self.assertFalse(render.done())
                capture = asyncio.create_task(callbacks[-1]())
                await asyncio.wait_for(downloading.wait(), 1)
                klippy.query_objects.assert_not_awaited()
                finish.set()
                await capture
                result = await asyncio.wait_for(render, 1)
                self.assertEqual(result["status"], "success")
                self.assertEqual(component.framecount, 1)
                shell.build_shell_command.side_effect = None
                shell.build_shell_command.return_value.run = mock.AsyncMock(
                    return_value=True
                )
                await component.newframe()
                args = shlex.split(shell.build_shell_command.call_args.args[0])
                self.assertEqual(Path(args[-1]), frames / "frame000002.jpg")

            asyncio.run(check())

    def test_failed_capture_discards_partial_frame_and_unblocks_render(self):
        with tempfile.TemporaryDirectory() as directory:
            component, _, _, _, shell, _ = self.make_component(directory)
            component.getWebcamConfig = mock.AsyncMock()
            frame = Path(component.temp_dir, "frame000001.jpg")

            async def fail(**kwargs):
                frame.write_bytes(b"partial")
                return False

            shell.build_shell_command.return_value.run = fail

            async def check():
                with mock.patch.object(timelapse.IOLoop, "current") as loop:
                    component.call_newframe(hyperlapse=True)
                    callback = loop.return_value.call_later.call_args.kwargs["callback"]
                await callback()
                result = await asyncio.wait_for(component.render(), 1)
                self.assertEqual(result["status"], "skipped")
                self.assertFalse(frame.exists())
                self.assertFalse(component.takingframe)

            asyncio.run(check())

    def test_reconnect_only_resumes_enabled_hyperlapse_without_cleanup(self):
        for state, enabled, mode, resume in [
            ("printing", True, "hyperlapse", True),
            ("standby", True, "hyperlapse", False),
            ("printing", False, "hyperlapse", False),
            ("printing", True, "layermacro", False),
        ]:
            with (
                self.subTest(state=state, enabled=enabled, mode=mode),
                tempfile.TemporaryDirectory() as directory,
            ):
                component, _, _, _, _, klippy = self.make_component(directory)
                component.config.update(enabled=enabled, mode=mode)
                frame = Path(component.temp_dir, "frame000001.jpg")
                frame.write_bytes(b"original")
                klippy.run_gcode = mock.AsyncMock()
                klippy.query_objects = mock.AsyncMock(return_value={
                    "print_stats": {"state": state}
                })
                asyncio.run(component.handle_klippy_ready())
                self.assertEqual(component.printing, state == "printing")
                self.assertEqual(component.hyperlapserunning, resume)
                self.assertEqual(frame.read_bytes(), b"original")
                action = "START" if resume else "STOP"
                self.assertIn("ACTION=" + action, klippy.run_gcode.call_args.args[0])

    def test_reconnect_while_paused_waits_for_resume(self):
        with tempfile.TemporaryDirectory() as directory:
            component, _, _, _, _, klippy = self.make_component(directory)
            klippy.query_objects = mock.AsyncMock(return_value={
                "print_stats": {"state": "paused"}
            })
            klippy.run_gcode = mock.AsyncMock()

            async def check():
                await component.handle_klippy_ready()
                self.assertFalse(component.hyperlapserunning)
                await component.handle_status_update({
                    "print_stats": {"state": "printing"}
                })
                self.assertTrue(component.hyperlapserunning)

            asyncio.run(check())

    def test_cancel_during_ready_query_prevents_stale_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            component, _, _, _, _, klippy = self.make_component(directory)
            klippy.run_gcode = mock.AsyncMock()

            async def query(*args, **kwargs):
                await component.handle_status_update({
                    "print_stats": {"state": "cancelled"}
                })
                return {"print_stats": {"state": "printing"}}

            klippy.query_objects = mock.AsyncMock(side_effect=query)
            asyncio.run(component.handle_klippy_ready())
            klippy.query_objects.assert_awaited_once()
            self.assertFalse(component.printing)
            self.assertFalse(component.hyperlapserunning)

    def test_restart_resumes_after_highest_existing_frame(self):
        with tempfile.TemporaryDirectory() as directory:
            frames = Path(directory, "frames")
            frames.mkdir()
            for name in ("frame000001.jpg", "frame000003.jpg", "frame-preview.jpg"):
                (frames / name).write_bytes(b"original")
            component, _, _, _, shell, _ = self.make_component(directory)
            component.config["mode"] = "layermacro"
            component.getWebcamConfig = mock.AsyncMock()
            shell.build_shell_command.return_value.run = mock.AsyncMock(
                return_value=True
            )
            self.assertEqual(component.lastframefile, "frame000003.jpg")
            asyncio.run(component.newframe())
            args = shlex.split(shell.build_shell_command.call_args.args[0])
            self.assertEqual(Path(args[-1]), frames / "frame000004.jpg")
            component.cleanup()
            self.assertEqual(component.framecount, 0)
            self.assertTrue((frames / "frame-preview.jpg").exists())

    def test_layer_capture_failure_does_not_overwrite_next_frame(self):
        with tempfile.TemporaryDirectory() as directory:
            component, _, _, _, shell, _ = self.make_component(directory)
            component.config["mode"] = "layermacro"
            component.getWebcamConfig = mock.AsyncMock()
            frames = Path(component.temp_dir)
            callbacks = []

            async def check():
                release = asyncio.Event()

                def build(command, callback):
                    path = Path(shlex.split(command)[-1])
                    index = shell.build_shell_command.call_count

                    async def run(**kwargs):
                        if index == 1:
                            await release.wait()
                            return False
                        path.write_text(str(index))
                        return True

                    return mock.Mock(run=run)

                shell.build_shell_command.side_effect = build
                with mock.patch.object(timelapse.IOLoop, "current") as loop:
                    for _ in range(3):
                        component.call_newframe()
                        args = loop.return_value.call_later.call_args
                        callbacks.append(args.kwargs["callback"])
                first, second = [asyncio.create_task(cb()) for cb in callbacks[:2]]
                await asyncio.sleep(0)
                release.set()
                await asyncio.gather(first, second)
                await callbacks[2]()

            asyncio.run(check())
            self.assertEqual((frames / "frame000001.jpg").read_text(), "2")
            self.assertEqual((frames / "frame000002.jpg").read_text(), "3")

    def test_deferred_outputs_keep_the_captured_job_name(self):
        with tempfile.TemporaryDirectory() as directory:
            component, _, _, _, shell, klippy = self.make_component(directory)
            component.config.update(mode="layermacro", previewimage=False)
            component.ffmpeg_installed = True
            component.getWebcamConfig = mock.AsyncMock()
            self.simulate_encoder(shell)

            async def check():
                klippy.query_objects.return_value = {
                    "print_stats": {"filename": "jobs/first part.gcode"}
                }
                await component.handle_gcode_response("File selected")
                Path(component.temp_dir, "frame000001.jpg").write_bytes(b"frame")
                component.captures_done.clear()
                render = asyncio.create_task(component.render())
                archive = asyncio.create_task(component.saveFramesZip())
                await asyncio.sleep(0)
                klippy.query_objects.return_value = {
                    "print_stats": {"filename": "second.gcode"}
                }
                start = asyncio.create_task(component.handle_gcode_response(
                    "File selected"
                ))
                await asyncio.sleep(0)
                component.captures_done.set()
                video, saved = await asyncio.gather(render, archive)
                await asyncio.wait_for(start, 1)
                self.assertEqual(video["printfile"], "first part.gcode")
                self.assertIn("first part.gcode", video["filename"])
                self.assertIn("first part.gcode", saved["zipfile"])

            asyncio.run(check())

    def test_new_print_waits_for_archive_and_archive_can_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            component, _, _, _, _, klippy = self.make_component(directory)
            frame = Path(component.temp_dir, "frame000001.jpg")
            frame.write_bytes(b"original")
            component.config["mode"] = "layermacro"

            async def check():
                klippy.query_objects = mock.AsyncMock(side_effect=RuntimeError("busy"))
                with self.assertRaisesRegex(RuntimeError, "busy"):
                    await component.saveFramesZip()
                self.assertFalse(component.saveisrunning)
                release = asyncio.Event()

                async def query(objects):
                    await release.wait()
                    return {}

                klippy.query_objects = query
                archive = asyncio.create_task(component.saveFramesZip())
                await asyncio.sleep(0)
                start = asyncio.create_task(component.handle_gcode_response(
                    "File selected"
                ))
                await asyncio.sleep(0)
                self.assertTrue(frame.exists())
                release.set()
                result = await archive
                await asyncio.wait_for(start, 1)
                self.assertFalse(frame.exists())
                with ZipFile(Path(component.out_dir, result["zipfile"])) as saved:
                    self.assertEqual(saved.read(frame.name), b"original")

            asyncio.run(check())

    def test_render_combines_camera_rotation_and_flips(self):
        with tempfile.TemporaryDirectory() as directory:
            component, _, _, _, shell, klippy = self.make_component(directory)
            component.getWebcamConfig = mock.AsyncMock()
            component.ffmpeg_installed = True
            component.config.update(rotation=270, duplicatelastframe=0,
                                    previewimage=False)
            Path(component.temp_dir, "frame000001.jpg").write_bytes(b"frame")
            klippy.query_objects = mock.AsyncMock(return_value={})
            self.simulate_encoder(shell)
            for rotation, horizontal, vertical, expected in [
                (270, False, True, "transpose=0"),
                (270, False, False, "transpose=2"),
                (90, True, False, "transpose=1,hflip"),
                (270, True, True, "transpose=0,hflip"),
                (180, True, False, "vflip"),
            ]:
                component.config.update(rotation=rotation, flip_x=horizontal,
                                        flip_y=vertical)
                asyncio.run(component.render())
                args = shlex.split(shell.build_shell_command.call_args.args[0])
                self.assertEqual(args[args.index("-vf") + 1], expected)

    def test_render_releases_running_state_on_preparation_error(self):
        with tempfile.TemporaryDirectory() as directory:
            component, _, _, _, _, klippy = self.make_component(directory)
            component.getWebcamConfig = mock.AsyncMock()
            component.ffmpeg_installed = True
            Path(component.temp_dir, "frame000001.jpg").write_bytes(b"frame")
            klippy.query_objects = mock.AsyncMock(
                side_effect=RuntimeError("status unavailable")
            )
            with self.assertRaisesRegex(RuntimeError, "status unavailable"):
                asyncio.run(component.render())
            self.assertFalse(component.renderisrunning)


if __name__ == "__main__":
    unittest.main()
