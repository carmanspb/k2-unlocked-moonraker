# Moonraker Timelapse component
#
# Copyright (C) 2021 Christoph Frei <fryakatkop@gmail.com>
#
# This file may be distributed under the terms of the GNU GPLv3 license.
# Source: https://github.com/mainsail-crew/moonraker-timelapse/blob/c7fff11e542b95e0e15b8bb1443cea8159ac0274/component/timelapse.py  # noqa: E501,W505
# Modified for K2 Unlocked, 2026-12-16: package defaults and capture safety fixes.
from __future__ import annotations
import logging
import math
import os
import re
import shutil
import shlex
import asyncio
from datetime import datetime
from tornado.ioloop import IOLoop
from zipfile import ZipFile

# Annotation imports
from typing import (
    TYPE_CHECKING,
    Dict,
    Any
)
if TYPE_CHECKING:
    from confighelper import ConfigHelper
    from .webcam import WebcamManager
    from websockets import WebRequest
    from . import shell_command
    from . import klippy_apis
    from . import database

    APIComp = klippy_apis.KlippyAPI
    SCMDComp = shell_command.ShellCommandFactory
    DBComp = database.MoonrakerDatabase


class Timelapse:

    def __init__(self, confighelper: ConfigHelper) -> None:

        # setup vars
        self.renderisrunning = False
        self.saveisrunning = False
        self.takingframe = False
        self.capture_lock = asyncio.Lock()
        self.pending_captures = 0
        self.captures_done = asyncio.Event()
        self.captures_done.set()
        self.framecount = 0
        self.render_frame_count = 0
        self.render_duplicates: set[str] = set()
        self.lastframefile = ""
        self.lastrenderprogress = 0
        self.lastcmdreponse = ""
        self.byrendermacro = False
        self.hyperlapserunning = False
        self.printing = False
        self.frame_job: str | None = None
        self.print_event_generation = 0
        self.resume_after_pause = False
        self.noWebcamDb = False

        self.confighelper = confighelper
        self.server = confighelper.get_server()
        self.klippy_apis: APIComp = self.server.lookup_component('klippy_apis')
        self.database: DBComp = self.server.lookup_component("database")

        # setup static (nonDB) settings
        out_dir_cfg = confighelper.get(
            "output_path", "~/timelapse/")
        temp_dir_cfg = confighelper.get(
            "frame_path", "/tmp/timelapse/")
        self.ffmpeg_binary_path = confighelper.get(
            "ffmpeg_binary_path", "/usr/bin/ffmpeg")
        self.wget_skip_cert = confighelper.getboolean(
            "wget_skip_cert_check", False)

        # Setup default config
        self.config: Dict[str, Any] = {
            'enabled': True,
            'mode': "layermacro",
            'camera': "",
            'snapshoturl': "http://localhost:8080/?action=snapshot",
            'stream_delay_compensation': 0.05,
            'gcode_verbose': False,
            'parkhead': False,
            'parkpos': "back_left",
            'park_custom_pos_x': 10.0,
            'park_custom_pos_y': 10.0,
            'park_custom_pos_dz': 0.0,
            'park_travel_speed': 100,
            'park_retract_speed': 15,
            'park_extrude_speed': 15,
            'park_retract_distance': 1.0,
            'park_extrude_distance': 1.0,
            'park_time': 0.1,
            'fw_retract': False,
            'hyperlapse_cycle': 30,
            'autorender': True,
            'constant_rate_factor': 23,
            'output_framerate': 30,
            'pixelformat': "yuv420p",
            'time_format_code': "%Y%m%d_%H%M",
            'extraoutputparams': "",
            'variable_fps': False,
            'targetlength': 10,
            'variable_fps_min': 5,
            'variable_fps_max': 60,
            'rotation': 0,
            'flip_x': False,
            'flip_y': False,
            'duplicatelastframe': 5,
            'previewimage': True,
            'saveframes': False
        }

        # Get Config from Database and overwrite defaults
        dbconfig: Any = self.database.get_item(
            "timelapse", "config", self.config
        )
        if isinstance(dbconfig, asyncio.Future):
            self.config.update(dbconfig.result())
        else:
            self.config.update(dbconfig)

        # Overwrite Config with fixed config made in moonraker.conf
        # this is a fallback to older setups and when the Frontend doesn't
        # support the settings endpoint
        self.overwriteDbconfigWithConfighelper()

        # check if ffmpeg is installed
        self.ffmpeg_installed = os.path.isfile(self.ffmpeg_binary_path)
        if not self.ffmpeg_installed:
            self.config['autorender'] = False
            logging.info(f"timelapse: {self.ffmpeg_binary_path} \
                        not found please install to use render functionality")

        # setup directories
        # remove trailing "/"
        out_dir_cfg = os.path.join(out_dir_cfg, '')
        temp_dir_cfg = os.path.join(temp_dir_cfg, '')
        # evaluate and expand "~"
        self.out_dir = os.path.expanduser(out_dir_cfg)
        self.temp_dir = os.path.expanduser(temp_dir_cfg)
        # create directories if they doesn't exist
        os.makedirs(self.temp_dir, exist_ok=True)
        os.makedirs(self.out_dir, exist_ok=True)
        # Klipper may still be printing when Moonraker restarts.
        frames = self._frame_files()
        if frames:
            self.lastframefile = os.path.basename(frames[-1])
            self.framecount = self._frame_number(self.lastframefile)

        # setup eventhandlers and endpoints
        file_manager = self.server.lookup_component("file_manager")
        file_manager.register_directory("timelapse",
                                        self.out_dir,
                                        full_access=True
                                        )
        file_manager.register_directory("timelapse_frames", self.temp_dir)
        self.server.register_notification("timelapse:timelapse_event")
        self.server.register_event_handler(
            "server:gcode_response", self.handle_gcode_response)
        self.server.register_event_handler(
            "server:status_update", self.handle_status_update)
        self.server.register_event_handler(
            "server:klippy_ready", self.handle_klippy_ready)
        self.server.register_remote_method(
            "timelapse_newframe", self.call_newframe)
        self.server.register_remote_method(
            "timelapse_saveFrames", self.call_saveFramesZip)
        self.server.register_remote_method(
            "timelapse_render", self.call_render)
        self.server.register_endpoint(
            "/machine/timelapse/render", ['POST'], self.render)
        self.server.register_endpoint(
            "/machine/timelapse/saveframes", ['POST'], self.saveFramesZip)
        self.server.register_endpoint(
            "/machine/timelapse/settings", ['GET', 'POST'],
            self.webrequest_settings)
        self.server.register_endpoint(
            "/machine/timelapse/lastframeinfo", ['GET'],
            self.webrequest_lastframeinfo)

    async def component_init(self) -> None:
        await self.getWebcamConfig()

    def overwriteDbconfigWithConfighelper(self) -> None:
        blockedsettings = []

        for config in self.confighelper.get_options():
            if config in self.config:
                configtype = type(self.config[config])
                if configtype == str:
                    self.config[config] = self.confighelper.get(config)
                elif configtype == bool:
                    self.config[config] = self.confighelper.getboolean(config)
                elif configtype == int:
                    self.config[config] = self.confighelper.getint(config)
                elif configtype == float:
                    self.config[config] = self.confighelper.getfloat(config)

                # add the config to list of blockedsettings
                blockedsettings.append(config)

        # append the list of blockedsettings to the config dict
        self.config.update({'blockedsettings': blockedsettings})
        logging.debug(f"blockedsettings {self.config['blockedsettings']}")

    async def getWebcamConfig(self) -> None:
        # Read Webcam config from Database
        webcam_name = self.config['camera']
        try:
            wcmgr: WebcamManager = self.server.lookup_component("webcam")
            cams = wcmgr.get_webcams()

            if not cams:
                logging.info("WARNING: no camera configured, " +
                             "using the fallback config")
                fallback = {'snapshot_url': self.config['snapshoturl'],
                            'rotation': self.config['rotation'],
                            'flip_horizontal': self.config['flip_x'],
                            'flip_vertical': self.config['flip_y']
                            }
                self.parseWebcamConfig(fallback)
                return

            if webcam_name and webcam_name in cams:
                camera = cams[webcam_name]
            else:
                camera = list(cams.values())[0]

            self.parseWebcamConfig(camera.as_dict())

        except Exception as e:
            logging.info(f"something went wrong getting"
                         f"Cam Camera:{webcam_name} from Database. "
                         f"Exception: {e}"
                         )

    def parseWebcamConfig(self, webcamconfig) -> None:
        snapshoturl = webcamconfig['snapshot_url']
        flip_x = webcamconfig['flip_horizontal']
        flip_y = webcamconfig['flip_vertical']
        rotation = webcamconfig['rotation']

        oldWebcamConfig = {"url": self.config['snapshoturl'],
                           "flip_x": self.config['flip_x'],
                           "flip_y": self.config['flip_y'],
                           "rotation": self.config['rotation']
                           }

        self.config['snapshoturl'] = self.confighelper.get('snapshoturl',
                                                           snapshoturl
                                                           )
        self.config['flip_x'] = self.confighelper.getboolean('flip_x',
                                                             flip_x
                                                             )
        self.config['flip_y'] = self.confighelper.getboolean('flip_y',
                                                             flip_y
                                                             )
        self.config['rotation'] = self.confighelper.getint('rotation',
                                                           rotation
                                                           )

        if not self.config['snapshoturl'].startswith('http'):
            if not self.config['snapshoturl'].startswith('/'):
                self.config['snapshoturl'] = "http://localhost/" + \
                                             self.config['snapshoturl']
            else:
                self.config['snapshoturl'] = "http://localhost" + \
                                             self.config['snapshoturl']

        # check if settings have changed and if so creat log entry
        newWebcamConfig = {"url": self.config['snapshoturl'],
                           "flip_x": self.config['flip_x'],
                           "flip_y": self.config['flip_y'],
                           "rotation": self.config['rotation']
                           }

        if not oldWebcamConfig == newWebcamConfig:
            logging.info("snapshoturl: "
                         f"{self.config['snapshoturl']}, "
                         f"Flip V/H: {self.config['flip_y']}/"
                         f"{self.config['flip_y']}, "
                         f"rotation: {self.config['rotation']}"
                         )

    async def webrequest_lastframeinfo(self,
                                       webrequest: WebRequest
                                       ) -> Dict[str, Any]:
        return {
            'framecount': self.framecount,
            'lastframefile': self.lastframefile
        }

    async def webrequest_settings(self,
                                  webrequest: WebRequest
                                  ) -> Dict[str, Any]:
        action = webrequest.get_action()
        if action == 'POST':

            args = webrequest.get_args()
            logging.debug("webreq_args: " + str(args))

            gcodechange = False
            settingsWithGcodechange = [
                'enabled', 'parkhead',
                'parkpos', 'park_custom_pos_x',
                'park_custom_pos_y', 'park_custom_pos_dz',
                'park_travel_speed', 'park_retract_speed',
                'park_extrude_speed', 'park_retract_distance',
                'park_extrude_distance', 'park_time', 'fw_retract'
            ]
            modechanged = False

            for setting in args:
                if setting in self.config:
                    settingtype = type(self.config[setting])
                    if setting == "snapshoturl":
                        logging.debug(
                            "snapshoturl cannot be changed via webrequest")
                        continue
                    elif settingtype == str:
                        settingvalue = webrequest.get(setting)
                    elif settingtype == bool:
                        settingvalue = webrequest.get_boolean(setting)
                    elif settingtype == int:
                        settingvalue = webrequest.get_int(setting)
                    elif settingtype == float:
                        settingvalue = webrequest.get_float(setting)

                    self.config[setting] = settingvalue

                    self.database.insert_item(
                        "timelapse",
                        f"config.{setting}",
                        settingvalue
                    )

                    if setting == "camera":
                        if not self.noWebcamDb:
                            await self.getWebcamConfig()
                        else:
                            logging.info("Webcam Namespace not intialized, "
                                         "please restart moonraker service!")

                    if setting in settingsWithGcodechange:
                        gcodechange = True

                    if setting == "mode":
                        modechanged = True

                    logging.debug(f"changed setting: {setting} "
                                  f"value: {settingvalue} "
                                  f"type: {settingtype}"
                                  )

            if modechanged:
                if self.config['mode'] == "hyperlapse":
                    if not self.hyperlapserunning:
                        if self.printing:
                            ioloop = IOLoop.current()
                            ioloop.spawn_callback(self.start_hyperlapse)
                else:
                    if self.hyperlapserunning:
                        ioloop = IOLoop.current()
                        ioloop.spawn_callback(self.stop_hyperlapse)
            if gcodechange:
                ioloop = IOLoop.current()
                ioloop.spawn_callback(self.setgcodevariables)

        return self.config

    async def handle_klippy_ready(self) -> None:
        generation = self.print_event_generation
        await self.setgcodevariables()
        status: dict[str, Any] = await self.klippy_apis.query_objects(
            {"print_stats": ["state", "filename"]}, default={}
        )
        if generation != self.print_event_generation:
            return
        # A continuing print won't emit File selected again. Keep its frames.
        stats = status.get("print_stats", {})
        state = stats.get("state")
        if state in ("printing", "paused") and self.frame_job is None:
            self.frame_job = os.path.basename(stats.get("filename", ""))
        self.resume_after_pause = state == "paused"
        self.printing = state == "printing"
        if (
            self.printing and self.config['enabled']
            and self.config['mode'] == "hyperlapse"
        ):
            await self.start_hyperlapse()
        else:
            await self.stop_hyperlapse()

    async def setgcodevariables(self) -> None:
        gcommand = "_SET_TIMELAPSE_SETUP " \
            + f" ENABLE={self.config['enabled']}" \
            + f" VERBOSE={self.config['gcode_verbose']}" \
            + f" PARK_ENABLE={self.config['parkhead']}" \
            + f" PARK_POS={self.config['parkpos']}" \
            + f" CUSTOM_POS_X={self.config['park_custom_pos_x']}" \
            + f" CUSTOM_POS_Y={self.config['park_custom_pos_y']}" \
            + f" CUSTOM_POS_DZ={self.config['park_custom_pos_dz']}" \
            + f" TRAVEL_SPEED={self.config['park_travel_speed']}" \
            + f" RETRACT_SPEED={self.config['park_retract_speed']}" \
            + f" EXTRUDE_SPEED={self.config['park_extrude_speed']}" \
            + f" RETRACT_DISTANCE={self.config['park_retract_distance']}" \
            + f" EXTRUDE_DISTANCE={self.config['park_extrude_distance']}" \
            + f" PARK_TIME={self.config['park_time']}" \
            + f" FW_RETRACT={self.config['fw_retract']}" \

        logging.debug(f"run gcommand: {gcommand}")
        try:
            await self.klippy_apis.run_gcode(gcommand)
        except self.server.error:
            msg = f"Error executing GCode {gcommand}"
            logging.exception(msg)

    def call_newframe(self, macropark=False, hyperlapse=False) -> None:
        if self.config['enabled']:
            if self.config['mode'] == "hyperlapse":
                if hyperlapse:
                    if not self.takingframe:
                        self.takingframe = True
                        self.spawn_newframe_callbacks()
                    else:
                        logging.info("last take frame hasn't completed"
                                     + " ignoring take frame command"
                                     )
                else:
                    logging.info("ignoring non hyperlapse triggered macros"
                                 + "in hyperlapse mode"
                                 )
            else:
                self.spawn_newframe_callbacks()
        else:
            logging.info("NEW_FRAME macro ignored timelapse is disabled")

    def spawn_newframe_callbacks(self) -> None:
        ioloop = IOLoop.current()
        # release parked head after park time is passed
        park_time = self.config['park_time']
        ioloop.call_later(delay=park_time, callback=self.release_parkedhead)
        if self.renderisrunning:
            self.takingframe = False
            return
        # Count delayed callbacks too, before the first byte reaches disk.
        self.pending_captures += 1
        self.captures_done.clear()
        stream_delay = self.config['stream_delay_compensation']
        ioloop.call_later(delay=stream_delay, callback=self._capture_frame)

    async def _capture_frame(self) -> None:
        try:
            await self.newframe()
        finally:
            self.pending_captures -= 1
            if not self.pending_captures:
                self.takingframe = False
                self.captures_done.set()

    async def release_parkedhead(self) -> None:
        gcommand = "SET_GCODE_VARIABLE " \
            + "MACRO=TIMELAPSE_TAKE_FRAME " \
            + "VARIABLE=takingframe VALUE=False"

        logging.debug(f"run gcommand: {gcommand}")
        try:
            await self.klippy_apis.run_gcode(gcommand)
        except self.server.error:
            msg = f"Error executing GCode {gcommand}"
            logging.exception(msg)

    async def start_hyperlapse(self) -> None:
        hyperlapse_cycle = self.config['hyperlapse_cycle']
        park_time = self.config['park_time']
        timediff = hyperlapse_cycle - park_time
        if timediff >= 1:
            gcommand = "HYPERLAPSE ACTION=START" \
                       + f" CYCLE={hyperlapse_cycle}"

            logging.debug(f"run gcommand: {gcommand}")
            try:
                await self.klippy_apis.run_gcode(gcommand)
            except self.server.error:
                msg = f"Error executing GCode {gcommand}"
                logging.exception(msg)
            else:
                self.hyperlapserunning = self.printing
        else:
            logging.info("WARNING: Blocked start of Hyperlapse, because "
                         f"hyperlapse_cycle ({hyperlapse_cycle}s) is smaller "
                         f"then or to close to park_time ({park_time}s)"
                         )

    async def stop_hyperlapse(self) -> None:
        gcommand = "HYPERLAPSE ACTION=STOP"

        logging.debug(f"run gcommand: {gcommand}")
        try:
            await self.klippy_apis.run_gcode(gcommand)
        except self.server.error:
            msg = f"Error executing GCode {gcommand}"
            logging.exception(msg)
        self.hyperlapserunning = False

    async def newframe(self) -> None:
        # A failed download can reuse its number only before the next allocation.
        async with self.capture_lock:
            await self._download_frame()

    async def _download_frame(self) -> None:
        await self.getWebcamConfig()

        options = ""
        if self.wget_skip_cert:
            options += "--no-check-certificate "

        self.framecount += 1
        framefile = "frame" + str(self.framecount).zfill(6) + ".jpg"
        cmd = ("wget " + options + shlex.quote(self.config['snapshoturl'])
               + " -O " + shlex.quote(self.temp_dir + framefile))
        logging.debug(f"cmd: {cmd}")

        shell_cmd: SCMDComp = self.server.lookup_component('shell_command')
        scmd = shell_cmd.build_shell_command(cmd, None)
        cmdstatus = False
        try:
            cmdstatus = await scmd.run(timeout=2., verbose=False)
        except Exception:
            logging.exception(f"Error running cmd '{cmd}'")

        result = {'action': 'newframe'}
        if cmdstatus:
            self.lastframefile = framefile
            result.update({
                'frame': str(self.framecount),
                'framefile': framefile,
                'status': 'success'
            })
        else:
            logging.info(f"getting newframe failed: {cmd}")
            self.framecount -= 1
            try:
                os.remove(self.temp_dir + framefile)
            except FileNotFoundError:
                pass
            result.update({'status': 'error'})

        self.notify_event(result)

    async def handle_status_update(self, status: Dict[str, Any]) -> None:
        state = status.get("print_stats", {}).get("state")
        if state == "printing" and self.resume_after_pause:
            self.resume_after_pause = False
            self.printing = True
            if self.config['enabled'] and self.config['mode'] == "hyperlapse":
                await self.start_hyperlapse()
        elif state in ("cancelled", "error"):
            self.resume_after_pause = False
            self.print_event_generation += 1
            self.printing = False
            IOLoop.current().spawn_callback(self.stop_hyperlapse)

    async def handle_gcode_response(self, gresponse: str) -> None:
        if gresponse in ("File selected", "Done printing file"):
            self.resume_after_pause = False
        if gresponse == "File selected":
            self.print_event_generation += 1
            generation = self.print_event_generation
            # Keep the previous print's files until all readers and writers finish.
            while self.renderisrunning or self.saveisrunning or self.pending_captures:
                await asyncio.sleep(0.25)
            if generation != self.print_event_generation:
                return
            self.cleanup()
            self.printing = True
            try:
                job = await self._current_job()
            except self.server.error:
                job = ""
            if generation != self.print_event_generation:
                return
            self.frame_job = job

            # start hyperlapse if mode is set
            if self.config['mode'] == "hyperlapse":
                ioloop = IOLoop.current()
                ioloop.spawn_callback(self.start_hyperlapse)

        elif gresponse == "Done printing file":
            self.print_event_generation += 1
            # print_done
            self.printing = False

            # stop hyperlapse if mode is set
            if self.config['mode'] == "hyperlapse":
                ioloop = IOLoop.current()
                ioloop.spawn_callback(self.stop_hyperlapse)

            if self.config['enabled']:
                if self.config['saveframes']:
                    ioloop = IOLoop.current()
                    ioloop.spawn_callback(self.saveFramesZip)
                if self.config['autorender']:
                    ioloop = IOLoop.current()
                    ioloop.spawn_callback(self.render)

    async def _current_job(self) -> str:
        status = await self.klippy_apis.query_objects({"print_stats": ["filename"]})
        return os.path.basename(status.get("print_stats", {}).get("filename", ""))

    async def _frame_job_name(self) -> str:
        # Frames recovered without a selection event may lack job metadata.
        if self.frame_job is None:
            return await self._current_job()
        return self.frame_job

    @staticmethod
    def _frame_number(path: str) -> int:
        return int(os.path.basename(path)[5:-4])

    def _frame_files(self) -> list[str]:
        with os.scandir(self.temp_dir) as entries:
            frames = [
                entry.path for entry in entries
                if re.fullmatch(r"frame[0-9]{6,}\.jpg", entry.name)
                and entry.is_file(follow_symlinks=False)
                and entry.path not in self.render_duplicates
            ]
        return sorted(frames, key=self._frame_number)

    def cleanup(self) -> None:
        logging.debug("cleanup frame directory")
        for filepath in self._frame_files():
            os.remove(filepath)
        self.framecount = 0
        self.frame_job = None
        self.lastframefile = ""

    def call_saveFramesZip(self) -> None:
        ioloop = IOLoop.current()
        ioloop.spawn_callback(self.saveFramesZip)

    async def saveFramesZip(self, webrequest=None):
        result = {'action': 'saveframes'}
        if self.saveisrunning:
            return {**result, 'status': 'running'}

        self.saveisrunning = True
        try:
            await self.captures_done.wait()
            filelist = self._frame_files()
            if not filelist:
                return {**result, 'status': 'skipped'}

            gcodefilename = await self._frame_job_name()

            # prepare output filename
            now = datetime.now()
            date_time = now.strftime(self.config['time_format_code'])
            outfile = f"timelapse_{gcodefilename}_{date_time}"
            outfileFull = outfile + "_frames.zip"

            with ZipFile(self.out_dir + outfileFull, "w") as archive:
                for frame in filelist:
                    archive.write(frame, os.path.basename(frame))

            logging.info(f"saved frames: {outfile}_frames.zip")

            result.update({
                'status': 'finished',
                'zipfile': outfileFull
            })

        finally:
            self.saveisrunning = False

        return result

    def _camera_filter(self) -> str:
        rotation = self.config['rotation']
        horizontal = self.config['flip_x']
        vertical = self.config['flip_y']
        filters = []
        if rotation in (90, 270):
            # Transpose can apply the vertical flip in the same pass.
            if rotation == 90:
                filters.append("transpose=3" if vertical else "transpose=1")
            else:
                filters.append("transpose=0" if vertical else "transpose=2")
            vertical = False
        elif rotation == 180:
            horizontal, vertical = not horizontal, not vertical
        elif rotation:
            filters.append(f"rotate={math.radians(rotation)}")
        if horizontal:
            filters.append("hflip")
        if vertical:
            filters.append("vflip")
        return " -vf " + shlex.quote(",".join(filters)) if filters else ""

    def call_render(self, byrendermacro=False) -> None:
        self.byrendermacro = byrendermacro
        ioloop = IOLoop.current()
        ioloop.spawn_callback(self.render)

    async def render(self, webrequest=None):
        result = {'action': 'render'}
        if self.renderisrunning:
            return await self._finish_render(
                result, "running", "render is already running"
            )
        self.renderisrunning = True
        try:
            await self.captures_done.wait()
            filelist = self._frame_files()
            await self.getWebcamConfig()

            if not filelist:
                msg = "no frames to render, skip"
                status = "skipped"
            elif not self.ffmpeg_installed:
                msg = f"{self.ffmpeg_binary_path} not found, please install ffmpeg"
                status = "error"
                logging.info(f"timelapse: {msg}")
            else:
                gcodefilename = await self._frame_job_name()

                # prepare output filename
                now = datetime.now()
                date_time = now.strftime(self.config['time_format_code'])
                inputfiles = self.temp_dir + "frame%6d.jpg"
                outfile = f"timelapse_{gcodefilename}_{date_time}"

                self.render_frame_count = len(filelist)
                last_number = self._frame_number(filelist[-1])
                for i in range(self.config['duplicatelastframe']):
                    nextframe = last_number + i + 1
                    duplicate = self.temp_dir + f"frame{nextframe:06d}.jpg"
                    if os.path.exists(duplicate):
                        break
                    self.render_duplicates.add(duplicate)
                    try:
                        shutil.copy(filelist[-1], duplicate)
                    except OSError as err:
                        logging.info(f"duplicating last frame failed: {err}")
                        break
                    self.render_frame_count += 1

                # variable framerate
                if self.config['variable_fps']:
                    duration = self.config['targetlength']
                    fps = int(self.render_frame_count / duration)
                    fps = max(min(fps,
                                  self.config['variable_fps_max']),
                              self.config['variable_fps_min'])
                else:
                    fps = self.config['output_framerate']

                filterParam = self._camera_filter()

                # build shell command
                cmd = self.ffmpeg_binary_path \
                    + " -r " + str(fps) \
                    + " -i " + shlex.quote(inputfiles) \
                    + filterParam \
                    + " -threads 2 -g 5" \
                    + " -crf " + str(self.config['constant_rate_factor']) \
                    + " -vcodec libx264" \
                    + " -pix_fmt " + self.config['pixelformat'] \
                    + " -an" \
                    + " " + self.config['extraoutputparams'] \
                    + " " + shlex.quote(self.temp_dir + outfile + ".mp4") + " -y"

                # log and notify ws
                logging.info(f"start FFMPEG: {cmd}")
                result.update({
                    'status': 'started',
                    'framecount': str(self.render_frame_count),
                    'settings': {
                        'framerate': fps,
                        'crf': self.config['constant_rate_factor'],
                        'pixelformat': self.config['pixelformat']
                    }
                })

                # run the command
                shell_cmd: SCMDComp = self.server.lookup_component('shell_command')
                self.notify_event(result.copy())
                cmdstatus = False
                try:
                    scmd = shell_cmd.build_shell_command(cmd, self.ffmpeg_cb)
                    cmdstatus = await scmd.run(verbose=True,
                                               log_complete=False,
                                               timeout=9999999999,
                                               )
                except Exception:
                    logging.exception(f"Error running cmd '{cmd}'")

                if not cmdstatus:
                    status = "error"
                    msg = f"Rendering Video failed: {cmd} : {self.lastcmdreponse}"
                    result.update({
                        'cmd': cmd,
                        'cmdresponse': self.lastcmdreponse
                    })
                else:
                    result.pop("settings")
                    try:
                        shutil.move(self.temp_dir + outfile + ".mp4",
                                    self.out_dir + outfile + ".mp4")
                    except OSError as err:
                        status = "error"
                        msg = "Could not save video to the recordings directory"
                        logging.info(f"{msg}: {err}")
                    else:
                        status = "success"
                        msg = f"Rendering Video successful: {outfile}.mp4"

                if status == "success":
                    result.update({
                        'filename': f"{outfile}.mp4",
                        'printfile': gcodefilename
                    })
                    # copy image preview
                    if self.config['previewimage']:
                        previewFile = f"{outfile}.jpg"
                        previewFilePath = self.out_dir + previewFile
                        previewSrc = filelist[-1:][0]
                        try:
                            shutil.copy(previewSrc, previewFilePath)
                        except OSError as err:
                            logging.info(f"copying preview image failed: {err}")
                        else:
                            result.update({
                                'previewimage': previewFile
                            })

                        # apply rotation previewimage if needed
                        if filterParam or self.config['extraoutputparams']:
                            cmd = self.ffmpeg_binary_path \
                                + " -i " + shlex.quote(previewSrc) \
                                + filterParam \
                                + " -an" \
                                + " " + self.config['extraoutputparams'] \
                                + " " + shlex.quote(previewFilePath) + " -y"

                            logging.info(f"Rotate preview image cmd: {cmd}")

                            scmd = shell_cmd.build_shell_command(cmd)
                            try:
                                cmdstatus = await scmd.run(verbose=True,
                                                           log_complete=False,
                                                           timeout=9999999999,
                                                           )
                            except Exception:
                                logging.exception(f"Error running cmd '{cmd}'")


        finally:
            for duplicate in self.render_duplicates:
                try:
                    os.remove(duplicate)
                except OSError as err:
                    logging.info(f"remove duplicate failed: {err}")
            self.render_duplicates.clear()
            self.renderisrunning = False
        return await self._finish_render(result, status, msg)

    async def _finish_render(self, result, status, msg):

        # log and notify ws
        logging.info(msg)
        result.update({
            'status': status,
            'msg': msg
        })
        self.notify_event(result)

        # confirm render finish to stop the render macro loop
        if self.byrendermacro:
            gcommand = "SET_GCODE_VARIABLE " \
                       + "MACRO=TIMELAPSE_RENDER VARIABLE=render VALUE=False"
            logging.debug(f"run gcommand: {gcommand}")
            try:
                await self.klippy_apis.run_gcode(gcommand)
            except self.server.error:
                msg = f"Error executing GCode {gcommand}"
                logging.exception(msg)
            self.byrendermacro = False

        return result

    def ffmpeg_cb(self, response):
        # logging.debug(f"ffmpeg_cb: {response}")
        self.lastcmdreponse = response.decode("utf-8")
        try:
            frame = re.search(
                r'(?<=frame=)*(\d+)(?=.+fps)', self.lastcmdreponse
            ).group()
        except AttributeError:
            return
        percent = int(frame) / self.render_frame_count * 100
        if percent > 100:
            percent = 100

        if self.lastrenderprogress != int(percent):
            self.lastrenderprogress = int(percent)
            # logging.debug(f"ffmpeg Progress: {self.lastrenderprogress}% ")
            result = {
                'action': 'render',
                'status': 'running',
                'progress': self.lastrenderprogress
            }
            self.notify_event(result)

    def notify_event(self, result: Dict[str, Any]) -> None:
        logging.debug(f"notify_event: {result}")
        self.server.send_event("timelapse:timelapse_event", result)


def load_component(config: ConfigHelper) -> Timelapse:
    return Timelapse(config)
