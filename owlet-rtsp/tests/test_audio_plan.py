from __future__ import annotations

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
        assert f"pipe:{plan.audio_read_fd}" in plan.input_args
        assert plan.output_args[plan.output_args.index("-c:v") + 1] == "copy"
        assert plan.output_args[plan.output_args.index("-c:a") + 1] == "aac"
        assert any("volume=6dB" in arg for arg in plan.output_args)
    finally:
        plan.close()
    assert plan.audio_read_fd is None and plan.audio_write_fd is None
    plan.close()  # closing twice is safe


@pytest.mark.parametrize("gain", ["loud", "31", "-21"])
def test_live_audio_rejects_bad_gain(monkeypatch, gain):
    monkeypatch.setenv("OWLET_V2_LIVE_AUDIO", "1")
    monkeypatch.setenv("OWLET_V2_AUDIO_GAIN_DB", gain)
    with pytest.raises(sources.SourceUnavailable):
        sources.native_plan(CAMERA)
