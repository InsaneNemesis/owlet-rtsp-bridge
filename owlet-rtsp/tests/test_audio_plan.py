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


def adts(payload: bytes) -> bytes:
    length = 7 + len(payload)
    header = bytes([0xFF, 0xF1, 0x50, 0x80 | (length >> 11), (length >> 3) & 0xFF, ((length & 7) << 5) | 0x1F, 0xFC])
    return header + payload


def test_split_adts_returns_whole_frames_and_resyncs():
    a, b = adts(b"a" * 20), adts(b"b" * 30)
    buffer = bytearray(b"junk" + a + b[:10])
    assert sources.split_adts(buffer) == [a]
    assert bytes(buffer) == b[:10]  # partial frame kept
    buffer += b[10:]
    assert sources.split_adts(buffer) == [b]
    assert buffer == bytearray()


def test_relay_drops_whole_frames_until_ffmpeg_reads_then_forwards(tmp_path):
    stale, fresh = adts(b"s" * 40), adts(b"f" * 40)
    heard = []

    async def run():
        fifo = str(tmp_path / "audio.aac")
        os.mkfifo(fifo)
        read_fd, write_fd = os.pipe()
        stop = asyncio.Event()
        relay = asyncio.create_task(sources.relay_audio(read_fd, fifo, stop, lambda: heard.append(1)))
        os.write(write_fd, stale * 3)  # nobody is reading yet
        await asyncio.sleep(0.05)
        reader = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
        os.write(write_fd, fresh[:20])  # half a frame waits for the rest
        await asyncio.sleep(0.05)
        os.write(write_fd, fresh[20:])
        await asyncio.sleep(0.05)
        got = os.read(reader, 1000)
        os.close(write_fd)  # native client exits
        dropped = await asyncio.wait_for(relay, 1)
        os.close(reader)
        os.close(read_fd)
        return got, dropped

    got, dropped = asyncio.run(run())
    assert got == fresh
    assert dropped == 3
    assert len(heard) == 4
