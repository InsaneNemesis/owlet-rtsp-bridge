"""Feed native H.264 video to the RTSP publisher."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import fcntl
import os
import re
import shutil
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
    output_args: list[str] | None = None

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


async def relay_audio(read_fd: int, fifo: str, stop: asyncio.Event) -> int:
    """Copy native audio into ffmpeg's FIFO, dropping what ffmpeg is not reading.

    Audio that arrives before ffmpeg opens its audio input, or while ffmpeg is
    behind, is dropped instead of queued. ffmpeg stamps audio on arrival, so a
    queue would become a fixed delay behind the video. Returns dropped bytes.
    """
    loop = asyncio.get_running_loop()
    os.set_blocking(read_fd, False)
    readable = asyncio.Event()
    loop.add_reader(read_fd, readable.set)
    out: int | None = None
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
                if out is None:
                    try:
                        out = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
                    except OSError as exc:
                        if exc.errno != errno.ENXIO:
                            raise
                        dropped += len(chunk)
                        continue
                    with contextlib.suppress(OSError):
                        fcntl.fcntl(out, _F_SETPIPE_SZ, _FIFO_BYTES)
                try:
                    written = os.write(out, chunk)
                except BlockingIOError:
                    written = 0
                except BrokenPipeError:
                    return dropped
                dropped += len(chunk) - written
        return dropped
    finally:
        loop.remove_reader(read_fd)
        if out is not None:
            os.close(out)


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
            relay = asyncio.create_task(relay_audio(plan.audio_read_fd, plan.audio_fifo, stop))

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
        stalled = False
        try:
            wait: float | None = None  # finding the camera can take minutes
            while not stop.is_set():
                try:
                    chunk = await asyncio.wait_for(proc.stdout.read(65536), wait)
                except asyncio.TimeoutError:
                    # The native client keeps waiting after a Wi-Fi drop.
                    # End the session so the worker reconnects in seconds.
                    stalled = True
                    break
                wait = settings.video_stall_seconds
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
            raise SourceUnavailable(f"no video for {settings.video_stall_seconds:g} s; reconnecting")
        if not stop.is_set():
            raise SourceUnavailable(detail or f"native client exited ({rc})")

    plan = Plan(
        input_args=["-f", "h264", "-r", "15", "-i", "pipe:0"],
        feeder=feed,
        note="Connecting. The first start can take 1 to 3 minutes while the camera port is found.",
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
