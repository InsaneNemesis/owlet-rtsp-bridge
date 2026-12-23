"""Feed native H.264 video to the RTSP publisher."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import fcntl
import os
import re
import select
import shutil
import time
import tempfile
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from . import db
from .settings import settings

Feeder = Callable[[asyncio.StreamWriter, asyncio.Event], Awaitable[None]]


class SourceUnavailable(RuntimeError):
    """Raised when a camera cannot be started; the message is shown in the UI."""


@dataclass
class Plan:
    input_args: list[str]
    feeder: Feeder
    note: str
    audio_read_fd: int | None = None
    audio_write_fd: int | None = None
    audio_fifo: str | None = None
    # time.time() of the last video chunk and audio frame from the camera.
    video_seen: float | None = None
    audio_seen: float | None = None
    output_args: list[str] | None = None
    # Video arguments for a second ffmpeg that draws the overlay. The first
    # ffmpeg then writes NUT to it instead of publishing.
    overlay_args: list[str] | None = None

    def close_audio_read(self) -> None:
        if self.audio_read_fd is not None:
            fd = self.audio_read_fd
            self.audio_read_fd = None
            os.close(fd)

    def close_audio_write(self) -> None:
        if self.audio_write_fd is not None:
            fd = self.audio_write_fd
            self.audio_write_fd = None
            os.close(fd)

    def close(self) -> None:
        self.close_audio_read()
        self.close_audio_write()
        if self.audio_fifo is not None:
            fifo = self.audio_fifo
            self.audio_fifo = None
            with contextlib.suppress(OSError):
                os.unlink(fifo)
            with contextlib.suppress(OSError):
                os.rmdir(os.path.dirname(fifo))


# Smallest pipe buffer Linux allows. Keeps any audio backlog in front of
# ffmpeg to a fraction of a second.
_F_SETPIPE_SZ = 1031
_FIFO_BYTES = 4096


def split_adts(buffer: bytearray) -> list[bytes]:
    """Remove and return the complete ADTS frames at the front of buffer.

    Bytes before a sync word are discarded. A partial frame stays in the
    buffer until the rest of it arrives.
    """
    frames = []
    while True:
        start = 0
        while start + 1 < len(buffer) and not (buffer[start] == 0xFF and buffer[start + 1] & 0xF6 == 0xF0):
            start += 1
        if start:
            del buffer[:start]
        if len(buffer) < 7:
            return frames
        length = ((buffer[3] & 0x03) << 11) | (buffer[4] << 3) | (buffer[5] >> 5)
        if length < 7:
            del buffer[:1]  # not a real header; keep searching
            continue
        if len(buffer) < length:
            return frames
        frames.append(bytes(buffer[:length]))
        del buffer[:length]


async def relay_audio(read_fd: int, fifo: str, stop: asyncio.Event,
                      on_frame: Callable[[], None] | None = None) -> int:
    """Copy native audio into ffmpeg's FIFO as whole ADTS frames.

    Audio that arrives before ffmpeg opens its audio input, or while ffmpeg is
    behind, is dropped instead of queued. ffmpeg stamps audio on arrival, so a
    queue would become a fixed delay behind the video. Frames are written one
    at a time; each is smaller than PIPE_BUF, so a write is all or nothing and
    a frame is never cut. Returns the number of dropped frames.
    """
    loop = asyncio.get_running_loop()
    os.set_blocking(read_fd, False)
    readable = asyncio.Event()
    loop.add_reader(read_fd, readable.set)
    out: int | None = None
    pending = bytearray()
    dropped = 0
    try:
        while not stop.is_set():
            await readable.wait()
            readable.clear()
            while True:
                try:
                    chunk = os.read(read_fd, 65536)
                except BlockingIOError:
                    break
                if not chunk:
                    return dropped
                pending += chunk
                if len(pending) > 65536:  # no sync word in a long stretch
                    del pending[:-8192]
                for frame in split_adts(pending):
                    if on_frame is not None:
                        on_frame()
                    if out is None:
                        try:
                            out = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
                        except OSError as exc:
                            if exc.errno != errno.ENXIO:
                                raise
                            dropped += 1
                            continue
                        with contextlib.suppress(OSError):
                            fcntl.fcntl(out, _F_SETPIPE_SZ, _FIFO_BYTES)
                    if len(frame) > select.PIPE_BUF:
                        dropped += 1  # could be split by a partial write
                        continue
                    try:
                        os.write(out, frame)
                    except BlockingIOError:
                        dropped += 1
                    except BrokenPipeError:
                        return dropped
        return dropped
    finally:
        loop.remove_reader(read_fd)
        if out is not None:
            os.close(out)


# Burned-in date/time label, opt-in with OWLET_OVERLAY=1. Drawing text means
# decoding and re-encoding every frame in software, so it costs CPU (about half
# a Pi 5 core at 1080p15) and a little latency. Off, the video is copied as is.
_OVERLAY_FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
_LABEL_OK = re.compile(r"[A-Za-z0-9 ._()#&+-]{0,40}")
_PRESETS = {"ultrafast", "superfast", "veryfast", "faster", "fast", "medium"}


def overlay_video_args() -> list[str] | None:
    """Arguments for the overlay ffmpeg, or None when the overlay is off.

    The overlay runs in a second ffmpeg that reads the first one's output.
    Decoding the camera's raw H.264 directly would lose the arrival times
    that keep video in step with audio; the NUT stream between the two
    keeps them.
    """
    if os.environ.get("OWLET_OVERLAY") != "1":
        return None
    variant = os.environ.get("OWLET_OVERLAY_VARIANT", "baseline").strip().lower()
    if variant not in {"baseline", "control", "a", "b", "c"}:
        raise SourceUnavailable("OWLET_OVERLAY_VARIANT must be baseline, control, A, B or C")
    label = os.environ.get("OWLET_OVERLAY_LABEL", "Owlet").strip()
    if not _LABEL_OK.fullmatch(label):
        raise SourceUnavailable("Overlay label: up to 40 letters, digits, spaces or . _ ( ) # & + -")
    preset = os.environ.get("OWLET_OVERLAY_PRESET", "veryfast").strip()
    if preset not in _PRESETS:
        raise SourceUnavailable(f"Overlay preset must be one of {', '.join(sorted(_PRESETS))}")
    maxrate = os.environ.get("OWLET_OVERLAY_MAXRATE", "2500k").strip()
    if not re.fullmatch(r"[1-9][0-9]{2,4}k", maxrate):
        raise SourceUnavailable("Overlay max rate must look like 2500k")
    font = os.environ.get("OWLET_OVERLAY_FONT", _OVERLAY_FONT)
    # Filter syntax: ':' separates options, so the clock's colons are escaped
    # twice, once for the option and once for the localtime argument.
    clock = r"%{localtime\:%Y-%m-%d  %I\\\:%M\\\:%S %p}"
    text = f"{clock} {label}" if label else clock
    draw = [f"text='{text}'"]
    if font and os.path.isfile(font):
        draw.insert(0, f"fontfile={font}")
    draw += ["x=w/40", "y=h/30", "fontsize=h/24", "fontcolor=white",
             "box=1", "boxcolor=black@0.4", "boxborderw=8"]
    bufsize = f"{int(maxrate[:-1]) * 2}k"
    chain = "drawtext=" + ":".join(draw)
    if variant == "control":
        chain = "null"  # Keep both stages and the encoder, omit only drawtext.
    if variant in {"a", "c"}:
        # Keep the absolute NUT timeline shared with audio. An output CFR
        # scheduler starting at zero can try to duplicate from the Unix epoch.
        chain = "fps=15:round=near," + chain
    params = "repeat-headers=1:fps=15"
    if variant in {"b", "c"}:
        # -threads 1 before the input applies to the decoder only.
        params += ":sliced-threads=0:slices=1"
    return [
        "-vf", chain,
        "-fps_mode", "passthrough",
        # The encoder would otherwise use a 1/15 s clock and give pairs of
        # frames the same timestamp. Players then flicker or show black.
        "-enc_time_base:v", "1/90000",
        # Match the camera's own stream: Main profile, level 4.0, and a
        # keyframe every second (15 frames).
        "-c:v", "libx264", "-preset", preset, "-tune", "zerolatency",
        "-profile:v", "main", "-level:v", "4.0",
        "-pix_fmt", "yuv420p", "-crf", "23",
        "-maxrate", maxrate, "-bufsize", bufsize,
        "-g", "15", "-keyint_min", "15",
        # Repeat SPS/PPS before every keyframe, as the camera does. Some
        # players (Protect's iOS app) show black without them in band.
        # The stream header should say 15 fps, as the camera's does. Left to
        # guess, x264 can declare 30 fps; Protect's iOS app then showed one
        # frame and black.
        "-x264-params", params,
        # The camera sends no SEI; drop x264's version banner too.
        "-bsf:v", "filter_units=remove_types=6",
    ]


def native_plan(camera: dict[str, Any]) -> Plan:
    ip = (camera.get("lan_ip") or "").strip()
    if not ip:
        raise SourceUnavailable("Set the camera's LAN IP")
    if not shutil.which("ffmpeg"):
        raise SourceUnavailable("ffmpeg is not installed")
    binary = shutil.which(settings.owlet_tutk_bin)
    if not binary:
        raise SourceUnavailable(f"native client not found: {settings.owlet_tutk_bin} (OWLET_TUTK_BIN)")
    uid = (camera.get("tutk_uid") or "").strip()
    password = camera.get("password")
    auth_key = camera.get("auth_key")
    if not uid or not password:
        raise SourceUnavailable("Sync the account to fetch the camera credentials")
    command = [
        binary, "stream", "--uid", uid, "--ip", ip, "--port", str(camera.get("lan_port") or "scan"),
        "--security", "dtls", "--resend", "--account", "admin", "--out", "-",
    ]
    if not camera.get("lan_port") and camera.get("seen_port"):
        command += ["--port-hint", str(camera["seen_port"])]
    cam_id = camera.get("id")

    async def feed(writer: asyncio.StreamWriter, stop: asyncio.Event) -> None:
        env = os.environ.copy()
        env["OWLET_TUTK_PASSWORD"] = password
        if auth_key:
            env["OWLET_TUTK_AUTHKEY"] = auth_key
        else:
            env.pop("OWLET_TUTK_AUTHKEY", None)
        env.pop("OWLET_AUDIO_FD", None)
        audio_fds = ()

        if plan.audio_write_fd is not None:
            env["OWLET_AUDIO_FD"] = str(plan.audio_write_fd)
            audio_fds = (plan.audio_write_fd,)

        try:
            proc = await asyncio.create_subprocess_exec(
                *command, env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                pass_fds=audio_fds,
            )
        finally:
            plan.close_audio_write()
        assert proc.stdout and proc.stderr

        relay = None
        if plan.audio_read_fd is not None and plan.audio_fifo is not None:
            def heard() -> None:
                plan.audio_seen = time.time()

            relay = asyncio.create_task(relay_audio(plan.audio_read_fd, plan.audio_fifo, stop, heard))

        async def last_error(stream: asyncio.StreamReader) -> str:
            tail = ""
            async for line in stream:
                text = line.decode("utf-8", "replace").strip()
                found = re.fullmatch(r"device port (\d+)", text)
                if found and cam_id is not None:
                    db.remember_port(cam_id, int(found.group(1)))
                elif text.startswith("[audio]"):
                    for secret in (password, auth_key):
                        if secret:
                            text = text.replace(secret, "[redacted]")
                    print(text, flush=True)
                elif text:
                    tail = text
            for secret in (password, auth_key):
                if secret:
                    tail = tail.replace(secret, "[redacted]")
            return tail

        stderr = asyncio.create_task(last_error(proc.stderr))
        stalled = ""
        try:
            wait: float | None = None  # finding the camera can take minutes
            while not stop.is_set():
                try:
                    chunk = await asyncio.wait_for(proc.stdout.read(65536), wait)
                except asyncio.TimeoutError:
                    # The native client keeps waiting after a Wi-Fi drop.
                    # End the session so the worker reconnects in seconds.
                    stalled = f"no video for {settings.video_stall_seconds:g} s"
                    break
                wait = settings.video_stall_seconds
                if chunk:
                    now = time.time()
                    first_video = plan.video_seen is None
                    plan.video_seen = now
                    if first_video:
                        video_started = now
                    if relay is not None:
                        # Audio that stops while video flows would otherwise
                        # go unnoticed. The first frame gets twice as long.
                        since = plan.audio_seen or video_started
                        limit = settings.video_stall_seconds * (1 if plan.audio_seen else 2)
                        if now - since > limit:
                            stalled = f"no audio for {now - since:.0f} s"
                            break
                if not chunk:
                    await proc.wait()
                    break
                writer.write(chunk)
                await writer.drain()
        finally:
            # A cancelled feeder can have a full stdout pipe. Drain it after
            # killing the child so the asyncio transport can finish wait().
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
            while await proc.stdout.read(65536):
                pass
            detail = await stderr
            rc = await proc.wait()
            if relay is not None:
                relay.cancel()
                with contextlib.suppress(asyncio.CancelledError, OSError):
                    await relay
        if stalled:
            raise SourceUnavailable(f"{stalled}; reconnecting")
        if not stop.is_set():
            raise SourceUnavailable(detail or f"native client exited ({rc})")

    plan = Plan(
        input_args=["-f", "h264", "-r", "15", "-i", "pipe:0"],
        feeder=feed,
        note="Connecting. The first start can take 1 to 3 minutes while the camera port is found.",
        overlay_args=overlay_video_args(),
    )

    if os.environ.get("OWLET_V2_LIVE_AUDIO") == "1":
        try:
            gain = float(os.environ.get("OWLET_V2_AUDIO_GAIN_DB", "10"))
        except ValueError:
            raise SourceUnavailable("Invalid audio gain")

        if not -20 <= gain <= 30:
            raise SourceUnavailable("Audio gain must be between -20 and 30 dB")

        plan.audio_read_fd, plan.audio_write_fd = os.pipe()
        plan.audio_fifo = os.path.join(tempfile.mkdtemp(prefix="owlet-audio-"), "audio.aac")
        os.mkfifo(plan.audio_fifo, 0o600)

        # Both inputs are stamped with the time they reach ffmpeg, and -copyts
        # keeps those stamps comparable across the two inputs. Without this,
        # video runs on an assumed 15 fps clock and audio on its sample count,
        # each starting at zero when ffmpeg first reads it, so audio starts
        # out of step and drifts further for as long as the session runs.
        plan.input_args = [
            "-copyts",
            "-use_wallclock_as_timestamps", "1",
            "-thread_queue_size", "512",
            "-probesize", "262144",
            "-analyzeduration", "1000000",
            "-f", "h264", "-i", "pipe:0",
            "-use_wallclock_as_timestamps", "1",
            "-thread_queue_size", "64",
            "-probesize", "8192",
            "-analyzeduration", "500000",
            "-f", "aac", "-i", plan.audio_fifo,
        ]

        plan.output_args = [
            "-map", "0:v:0",
            "-map", "1:a:0",
            "-c:v", "copy",
            "-c:a", "aac",
            "-ar", "48000",
            "-ac", "2",
            "-b:a", "128k",
            # async: small stretches absorb arrival jitter in the stamps.
            "-af", f"aresample=async=1000,volume={gain:g}dB,alimiter=limit=0.95:level=0",
        ]

    return plan
