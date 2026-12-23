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
    for name in ("OWLET_OVERLAY", "OWLET_OVERLAY_VARIANT", "OWLET_OVERLAY_LABEL", "OWLET_OVERLAY_PRESET",
                 "OWLET_OVERLAY_MAXRATE", "OWLET_OVERLAY_FONT", "OWLET_V2_LIVE_AUDIO"):
        monkeypatch.delenv(name, raising=False)


def test_overlay_off_copies_video():
    assert sources.overlay_video_args() is None
    plan = sources.native_plan(CAMERA)
    assert plan.output_args is None and plan.overlay_args is None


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
    assert args[args.index("-x264-params") + 1] == "repeat-headers=1:fps=15"
    assert args[args.index("-bsf:v") + 1] == "filter_units=remove_types=6"
    assert args[args.index("-enc_time_base:v") + 1] == "1/90000"
    assert args[args.index("-profile:v") + 1] == "main"
    assert args[args.index("-g") + 1] == "15"


def test_overlay_is_a_second_stage(monkeypatch):
    from app.media import MediaServer, WorkerManager
    monkeypatch.setenv("OWLET_OVERLAY", "1")
    monkeypatch.setenv("OWLET_V2_LIVE_AUDIO", "1")
    plan = sources.native_plan(CAMERA)
    try:
        # The publisher still copies the camera's video and writes NUT.
        first = WorkerManager(MediaServer())._ffmpeg_command(plan, "cam-x")
        assert first[first.index("-c:v") + 1] == "copy"
        assert first[-3:] == ["-f", "nut", "pipe:1"]
        second = WorkerManager(MediaServer())._overlay_command(plan, "cam-x")
        assert second[second.index("-f") + 1] == "nut"
        assert second[second.index("-threads") + 1] == "1"
        assert "libx264" in second and second[second.index("-c:a") + 1] == "copy"
        assert second[-1].endswith("/cam-x") and "-copyts" in second
    finally:
        plan.close()


def test_no_overlay_publishes_directly(monkeypatch):
    from app.media import MediaServer, WorkerManager
    plan = sources.native_plan(CAMERA)
    cmd = WorkerManager(MediaServer())._ffmpeg_command(plan, "cam-x")
    assert cmd[-5:-1] == ["-f", "rtsp", "-rtsp_transport", "tcp"]
    assert cmd[-1].endswith("/cam-x") and "nut" not in cmd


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


@pytest.mark.parametrize("variant", ["baseline", "control", "A", "B", "C"])
def test_overlay_experiment_changes_only_requested_options(monkeypatch, variant):
    monkeypatch.setenv("OWLET_OVERLAY", "1")
    expected = sources.overlay_video_args()
    vf = expected.index("-vf") + 1
    params = expected.index("-x264-params") + 1
    if variant == "control":
        expected[vf] = "null"
    if variant in {"A", "C"}:
        expected[vf] = "fps=15:round=near," + expected[vf]
    if variant in {"B", "C"}:
        expected[params] += ":sliced-threads=0:slices=1"
    monkeypatch.setenv("OWLET_OVERLAY_VARIANT", variant)
    assert sources.overlay_video_args() == expected


def test_variant_is_opt_in(monkeypatch):
    monkeypatch.setenv("OWLET_OVERLAY_VARIANT", "invalid")
    assert sources.overlay_video_args() is None
    monkeypatch.setenv("OWLET_OVERLAY", "1")
    with pytest.raises(sources.SourceUnavailable, match="OWLET_OVERLAY_VARIANT"):
        sources.overlay_video_args()
