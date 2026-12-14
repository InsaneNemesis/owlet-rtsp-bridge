from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import sources  # noqa: E402

CAMERA = {"id": 1, "lan_ip": "192.0.2.10", "tutk_uid": "ABCDEFGHJKLMNPRSTUVW", "password": "pw"}


@pytest.fixture(autouse=True)
def tools(monkeypatch):
    monkeypatch.setattr(sources.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.delenv("OWLET_V2_LIVE_AUDIO", raising=False)
    monkeypatch.delenv("OWLET_V2_AUDIO_GAIN_DB", raising=False)


def test_video_only_by_default():
    plan = sources.native_plan(CAMERA)
    assert plan.audio_read_fd is None and plan.audio_write_fd is None
    assert plan.output_args is None
    assert plan.input_args == ["-f", "h264", "-r", "15", "-i", "pipe:0"]


def test_live_audio_adds_aac_input_and_closes_pipes(monkeypatch):
    monkeypatch.setenv("OWLET_V2_LIVE_AUDIO", "1")
    monkeypatch.setenv("OWLET_V2_AUDIO_GAIN_DB", "6")
    plan = sources.native_plan(CAMERA)
    try:
        assert plan.audio_read_fd is not None and plan.audio_write_fd is not None
        assert plan.audio_fifo in plan.input_args
        assert os.path.exists(plan.audio_fifo)
        # Both inputs are stamped on arrival, on one shared clock.
        assert plan.input_args[0] == "-copyts"
        assert plan.input_args.count("-use_wallclock_as_timestamps") == 2
        assert "-r" not in plan.input_args
        assert plan.output_args[plan.output_args.index("-c:v") + 1] == "copy"
        assert plan.output_args[plan.output_args.index("-c:a") + 1] == "aac"
        assert any("volume=6dB" in arg for arg in plan.output_args)
    finally:
        plan.close()
    assert plan.audio_read_fd is None and plan.audio_write_fd is None
    assert plan.audio_fifo is None
    plan.close()  # closing twice is safe


@pytest.mark.parametrize("gain", ["loud", "31", "-21"])
def test_live_audio_rejects_bad_gain(monkeypatch, gain):
    monkeypatch.setenv("OWLET_V2_LIVE_AUDIO", "1")
    monkeypatch.setenv("OWLET_V2_AUDIO_GAIN_DB", gain)
    with pytest.raises(sources.SourceUnavailable):
        sources.native_plan(CAMERA)


def test_relay_drops_audio_until_ffmpeg_reads_then_forwards(tmp_path):
    async def run():
        fifo = str(tmp_path / "audio.aac")
        os.mkfifo(fifo)
        read_fd, write_fd = os.pipe()
        stop = asyncio.Event()
        relay = asyncio.create_task(sources.relay_audio(read_fd, fifo, stop))
        os.write(write_fd, b"stale" * 10)  # nobody is reading yet
        await asyncio.sleep(0.05)
        reader = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
        os.write(write_fd, b"fresh")
        await asyncio.sleep(0.05)
        got = os.read(reader, 100)
        os.close(write_fd)  # native client exits
        dropped = await asyncio.wait_for(relay, 1)
        os.close(reader)
        os.close(read_fd)
        return got, dropped

    got, dropped = asyncio.run(run())
    assert got == b"fresh"
    assert dropped == 50
