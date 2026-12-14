import subprocess
import logging
import asyncio
import shlex
import os
import re
from device import Device
from decouple import config
from utils import download_file

DEBUG = config('DEBUG', default=False, cast=bool)


class Camera(Device):
    """
    Attributes
    ----------
    name : str
        internal name of the camera (not necessarily identical to arlo)
    ffmpeg_out : str
        ffmpeg output string
    timeout: int
        motion timeout of live stream (seconds)
    status_interval: int
        interval of status messages from generator (seconds)
    stream: asyncio.subprocess.Process
        current ffmpeg stream (idle or active)
    """

    # Possible states
    STATES = [
        'idle',
        'streaming',  # arlo-streamer initiated the stream
        'watching',  # someone else initiated the stream
        ]

    def __init__(self, arlo_camera, ffmpeg_out,
                 motion_timeout, status_interval, last_image_idle,
                 default_resolution, watch_refresh_time):
        super().__init__(arlo_camera, status_interval)
        self.ffmpeg_out = shlex.split(ffmpeg_out.format(name=self.name))
        self.timeout = motion_timeout
        self.last_image_idle = last_image_idle
        self.watch_refresh_time = watch_refresh_time
        self._timeout_task = None
        self.motion = False
        self._state = None
        self._motion_event = asyncio.Event()
        self.stream = None
        self.proxy_stream = None
        self.proxy_reader, self.proxy_writer = os.pipe()
        self._pictures = asyncio.Queue()
        self._listen_pictures = False
        self._default_resolution = default_resolution
        self.resolution = None
        self.idle_video = None
        logging.info(f"Camera added: {self.name}")

    async def run(self):
        """
        Starts the camera, waits indefinitely for camera to become available.
        Creates event channel between pyaarlo callbacks and async generator.
        Listens for and passes events to handler.
        """
        while (
            self._arlo.is_unavailable
            or (self._arlo.has_batteries and self._arlo.battery_level == 0)
            or not self._arlo.is_on
        ):
            await asyncio.sleep(5)
        logging.info(f"{self.name} availaible, starting stream")

        # Start stream to get resolution
        await self._start_stream()
        self.stop_stream()

        # The camera may already have been set idle while unavailable (MQTT
        # STOP, Arlo state change). stop_stream() just killed that idle stream
        # and its video used the default resolution: rebuild it, and reset the
        # state so set_state('idle') starts the idle stream again.
        self.idle_video = None
        self._state = None
        await self.set_state('idle')
        asyncio.create_task(self._start_proxy_stream())
        await super().run()

    # Distributes events to correct handler
    async def on_event(self, attr, value):
        match attr:
            case 'motionDetected':
                await self.on_motion(value)
            case 'activityState':
                await self.on_arlo_state(value)
            case 'presignedLastImageData':
                if self._listen_pictures:
                    self.put_picture(value)
            case _:
                pass

    # Activates stream on motion
    async def on_motion(self, motion):
        """
        Handles motion events. Either starts live stream or resets
        live stream timeout.
        """
        self.motion = motion
        self._motion_event.set()
        logging.info(f"{self.name} motion: {motion}")
        if motion:
            await self.set_state('streaming')

        else:
            if self._timeout_task:
                self._timeout_task.cancel()
            if not motion:
                self._timeout_task = asyncio.create_task(
                    self._stream_timeout()
                    )

    async def on_arlo_state(self, state):
        """
        Handles pyaarlo state change, either requests stream or handles
        running stream.
        """
        if state == 'idle':
            match self.get_state():
                case 'streaming':
                    await self._start_stream()

                case 'watching':
                    await self.set_state('idle')

        elif state == 'userStreamActive' and self.get_state() != 'streaming':
            await self.set_state('watching')

    # Set state in accordance to STATES
    async def set_state(self, new_state):
        if new_state in self.STATES and new_state != self._state:
            self._state = new_state
            logging.info(f"{self.name} state: {new_state}")
            await self._on_state_change(new_state)

    def get_state(self):
        return self._state

    # Handle internal state change, stop or start stream
    async def _on_state_change(self, new_state):
        self._state_event.set()
        match new_state:
            case 'idle':
                self.stop_stream()
                asyncio.create_task(self._start_idle_stream())

            case 'streaming':
                await self._start_stream()

            case 'watching':
                await self._start_stream(self._arlo.get_stream_url)
                self._timeout_task = asyncio.create_task(
                    self._watch_timeout()
                    )

    async def _start_proxy_stream(self):
        """
        Start proxy stream. This is the continous video
        stream being sent from ffmpeg.
        """
        exit_code = 1
        while exit_code > 0:
            self.proxy_stream = await asyncio.create_subprocess_exec(
                *(['ffmpeg', '-i', 'pipe:'] + self.ffmpeg_out),
                stdin=self.proxy_reader,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE if DEBUG else subprocess.DEVNULL
                )

            if DEBUG:
                asyncio.create_task(
                    self._log_stderr(self.proxy_stream, 'proxy_stream')
                    )

            exit_code = await self.proxy_stream.wait()

            if exit_code > 0:
                logging.warning(
                    f"Proxy stream for {self.name} exited unexpectedly "
                    f"with code {exit_code}. Restarting..."
                    )
                await asyncio.sleep(3)

    async def _start_idle_stream(self):
        """
        Start idle picture, writing to the proxy stream
        """
        default_image_path = "eye.png"

        # Create video from last image if configured
        if self.last_image_idle:
            image_path = f"/tmp/{self.name}.jpg"
            last_image = await download_file(
                self._arlo.last_image, image_path
                )
            # Using last camera's thumbnail as idle stream if exists
            if last_image:
                logging.debug(
                    f"Last image found for {self.name}, setting as idle"
                )
                self.idle_video = await self._create_idle_video(image_path)

        # Either not configured for last_image_idle, or it failed to create
        # create idle video from default image to cameras resolution
        if not self.idle_video:
            self.idle_video = await self._create_idle_video(default_image_path)

        # Still no idle_video present, revert to default video
        if not self.idle_video:
            self.idle_video = "idle.mp4"

        logging.debug(f"{self.name}: idle video set to {self.idle_video}")

        exit_code = 1
        while exit_code > 0:
            self.stream = await asyncio.create_subprocess_exec(
                *['ffmpeg', '-re', '-stream_loop', '-1', '-i', self.idle_video,
                  '-c:v', 'copy',
                  '-c:a', 'copy',
                  '-bsf', 'dump_extra', '-f', 'mpegts', 'pipe:'],
                stdin=subprocess.DEVNULL,
                stdout=self.proxy_writer,
                stderr=subprocess.PIPE if DEBUG else subprocess.DEVNULL
                )

            if DEBUG:
                asyncio.create_task(
                    self._log_stderr(self.stream, 'idle_stream')
                    )

            exit_code = await self.stream.wait()

            if exit_code > 0:
                logging.warning(
                    f"Idle stream for {self.name} exited unexpectedly "
                    f"with code {exit_code}. Restarting..."
                    )
                await asyncio.sleep(3)

    async def _start_stream(self, stream_cmd=None):
        """
        Request stream, grab it, kill idle stream and start new ffmpeg instance
        writing to proxy.
        """
        if stream_cmd is None:
            stream_cmd = self._arlo.get_stream

        stream = await self.event_loop.run_in_executor(None, stream_cmd)

        if stream:
            self.stop_stream()

            self.stream = await asyncio.create_subprocess_exec(
                *['ffmpeg', '-i', stream, '-c:v', 'copy',
                  '-c:a', 'libmp3lame', '-ar', '44100',
                  '-bsf', 'dump_extra', '-f', 'mpegts', 'pipe:'],
                stdin=subprocess.DEVNULL,
                stdout=self.proxy_writer,
                stderr=subprocess.PIPE if DEBUG else subprocess.DEVNULL
                )

            if DEBUG:
                asyncio.create_task(
                    self._log_stderr(self.stream, 'live_stream')
                    )
        else:
            logging.debug(f"{self.name}: No stream available.")

        await self._set_resolution(stream)

    async def _stream_timeout(self):
        await asyncio.sleep(self.timeout)
        await self.set_state('idle')

    async def _watch_timeout(self):
        await asyncio.sleep(self.timeout)
        await self.set_state('idle')
        await asyncio.sleep(self.watch_refresh_time)
        if self._arlo.is_streaming:
            await self.set_state('watching')

    def stop_stream(self):
        """
        Stop live or idle stream (not proxy stream)
        """
        if self.stream:
            try:
                self.stream.kill()
            except ProcessLookupError:
                pass

    async def get_pictures(self):
        """
        Async generator, yields snapshots from pyaarlo
        """
        self._listen_pictures = True
        while True:
            yield self.name, await self._pictures.get()
            self._pictures.task_done()

    def put_picture(self, pic):
        """
        Put picture into the queue
        """
        try:
            self._pictures.put_nowait(pic)
        except asyncio.QueueFull:
            logging.info("picture queue full, ignoring")

    def get_status(self):
        return {
            "battery": self._arlo.battery_level,
            "state": self.get_state()
            }

    async def listen_motion(self):
        """
        Async generator, yields motion state on change
        """
        while True:
            await self._motion_event.wait()
            yield self.name, self.motion
            self._motion_event.clear()

    async def mqtt_control(self, payload):
        """
        Handles incoming MQTT commands
        """
        match payload.strip().upper().split():
            case ['START']:
                await self.set_state('streaming')
            case ['STOP']:
                await self.set_state('idle')
            case ['SNAPSHOT']:
                await self.event_loop.run_in_executor(
                    None, self._arlo.request_snapshot
                    )
            case ['BRIGHTNESS', value]:
                try:
                    value = int(value)
                    if not (-2 <= value <= 2):
                        raise ValueError
                    await self.event_loop.run_in_executor(
                        None, lambda: setattr(
                            self._arlo, 'brightness', int(value)
                            )
                    )
                    logging.info(f"{self.name} brightness set to: {value}")
                except ValueError:
                    logging.warning(f"Invalid value for brigthness: {value}")

    async def _create_idle_video(self, image_path):
        """
        Creates video from still image, with the cameras resolution.
        Reverts to default on failure.
        """
        output_path = f"{self.name}-idle.mp4"

        # The idle stream can be requested (MQTT STOP, Arlo state change)
        # before run() has found the resolution, e.g. while the camera is
        # unavailable. Use the default then, without storing it, so the real
        # resolution is still probed once the camera is available.
        width, height = self.resolution or self._default_resolution

        convert = await asyncio.create_subprocess_exec(
            *['ffmpeg',
              '-loop', '1', '-i', image_path,
              '-f', 'lavfi', '-i', 'anullsrc=r=16000:cl=mono',
              '-c:v', 'libx264',
              '-c:a', 'libmp3lame', '-ar', '44100', '-b:a', '8k',
              '-t', '5',
              '-pix_fmt', 'yuv420p', '-r', '24', '-g', '24', '-vf',
              f"scale={width}:{height}",
              '-f', 'mpegts', '-y', output_path],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE
            )

        if DEBUG:
            asyncio.create_task(
                self._log_stderr(convert, 'create_idle')
                )

        exit_code = await convert.wait()
        if exit_code > 0:
            logging.warning(
                f"{self.name}: failed to create idle video from {image_path}"
                )
            output_path = None

        return output_path

    async def _set_resolution(self, stream):
        if self.resolution:
            return

        if not stream:
            logging.warning(
                f"{self.name}: failed to find resolution, setting "
                f"default: {self._default_resolution}"
                )
            self.resolution = self._default_resolution
            return

        probe = await asyncio.create_subprocess_exec(
            *['ffprobe', '-v', 'error', '-select_streams', 'v:0',
              '-show_entries', 'stream=width,height', '-of', 'csv=p=0', stream
              ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL
            )
        stdout, _ = await probe.communicate()

        result = False

        if probe.returncode == 0:
            try:
                pattern = r"(\d{3,4}),(\d{3,4})"
                match = re.search(pattern, stdout.decode())
                if match:
                    result = (match.group(1), match.group(2))
            except UnicodeDecodeError:
                pass

        if not result:
            logging.warning(
                f"{self.name}: failed to find resolution, setting "
                f"default: {self._default_resolution}"
                )
            self.resolution = self._default_resolution
            return

        logging.debug(
            f"{self.name}: resolution found: {result}"
        )
        self.resolution = result

    async def _log_stderr(self, stream, label):
        """
        Continuously read from stderr and log the output.
        """
        while True:
            try:
                line = await stream.stderr.readline()
                if line:
                    logging.debug(
                        f"{self.name} - {label}: {line.decode().strip()}"
                        )
                else:
                    break
            except ValueError:
                pass

    async def shutdown_when_idle(self):
        """
        Shutdown camera, wait for idle
        """
        if self.get_state() != 'idle':
            logging.info(f"{self.name} active, waiting...")
            while self.get_state() != 'idle':
                await asyncio.sleep(1)
        self.shutdown(None)

    def shutdown(self, signal):
        """
        Immediate shutdown
        """
        logging.info(f"Shutting down {self.name}")
        for stream in [self.stream, self.proxy_stream]:
            try:
                stream.terminate()
            except Exception:
                pass
