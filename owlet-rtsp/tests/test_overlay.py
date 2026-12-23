from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import sources  # noqa: E402

CAMERA = {"id": 1, "lan_ip": "192.0.2.10", "tutk_uid": "ABCDEFGHJKLMNPRSTUVW", "password": "pw"}


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    monkeypatch.setattr(sources.shutil, "which", lambda name: f"/usr/bin/{name}")
    for name in ("OWLET_OVERLAY", "OWLET_OVERLAY_LABEL", "OWLET_OVERLAY_PRESET",
                 "OWLET_OVERLAY_MAXRATE", "OWLET_OVERLAY_FONT", "OWLET_V2_LIVE_AUDIO"):
        monkeypatch.delenv(name, raising=False)


def test_overlay_off_copies_video():
    assert sources.overlay_video_args() == ["-c:v", "copy"]
    assert sources.native_plan(CAMERA).output_args is None


def test_overlay_on_reencodes_with_label(monkeypatch):
    monkeypatch.setenv("OWLET_OVERLAY", "1")
    monkeypatch.setenv("OWLET_OVERLAY_LABEL", "Owlet Crib")
    args = sources.overlay_video_args()
    vf = args[args.index("-vf") + 1]
    assert vf.startswith("drawtext=")
    assert "Owlet Crib'" in vf
    assert r"%{localtime\:%Y-%m-%d  %I\\\:%M\\\:%S %p}" in vf
    assert args[args.index("-c:v") + 1] == "libx264"
    assert args[args.index("-preset") + 1] == "veryfast"
    assert args[args.index("-maxrate") + 1] == "2500k"
    assert args[args.index("-bufsize") + 1] == "5000k"
    assert args[args.index("-fps_mode") + 1] == "passthrough"
    assert args[args.index("-x264-params") + 1] == "repeat-headers=1"
    assert args[args.index("-enc_time_base:v") + 1] == "1/90000"
    assert args[args.index("-profile:v") + 1] == "main"
    assert args[args.index("-g") + 1] == "15"


def test_overlay_applies_to_video_only_and_audio_plans(monkeypatch):
    monkeypatch.setenv("OWLET_OVERLAY", "1")
    plan = sources.native_plan(CAMERA)
    assert "libx264" in plan.output_args and "-an" in plan.output_args
    assert plan.output_args[plan.output_args.index("-vf") + 1].startswith("drawtext=")
    monkeypatch.setenv("OWLET_V2_LIVE_AUDIO", "1")
    plan = sources.native_plan(CAMERA)
    try:
        assert "libx264" in plan.output_args
        vf = plan.output_args[plan.output_args.index("-vf") + 1]
        assert vf.startswith("setpts='if(isnan(PREV_OUTPTS)") and ",drawtext=" in vf
        assert plan.output_args[plan.output_args.index("-c:a") + 1] == "aac"
    finally:
        plan.close()


@pytest.mark.parametrize("label", ["a'b", "x:y", "50%", "back\\slash", "x" * 41, "semi;colon"])
def test_overlay_rejects_unsafe_labels(monkeypatch, label):
    monkeypatch.setenv("OWLET_OVERLAY", "1")
    monkeypatch.setenv("OWLET_OVERLAY_LABEL", label)
    with pytest.raises(sources.SourceUnavailable):
        sources.overlay_video_args()


@pytest.mark.parametrize("name,value", [("OWLET_OVERLAY_PRESET", "placebo"),
                                        ("OWLET_OVERLAY_MAXRATE", "2M"),
                                        ("OWLET_OVERLAY_MAXRATE", "-1k")])
def test_overlay_rejects_bad_settings(monkeypatch, name, value):
    monkeypatch.setenv("OWLET_OVERLAY", "1")
    monkeypatch.setenv(name, value)
    with pytest.raises(sources.SourceUnavailable):
        sources.overlay_video_args()


def test_missing_font_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("OWLET_OVERLAY", "1")
    monkeypatch.setenv("OWLET_OVERLAY_FONT", "/nonexistent.ttf")
    vf = sources.overlay_video_args()[1]
    assert "fontfile=" not in vf and vf.startswith("drawtext=text=")
