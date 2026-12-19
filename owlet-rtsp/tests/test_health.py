from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import main  # noqa: E402


def test_stream_is_stale_when_not_ready_or_bytes_stop(monkeypatch):
    monkeypatch.setattr(main, "_stream_seen", {})
    limit = main.settings.video_stall_seconds
    live = {"path": "cam", "ready": True, "bytes_received": 100}
    assert main.stale_streams([live], 0) == []
    assert main.stale_streams([dict(live, bytes_received=200)], limit + 5) == []
    # No new bytes for longer than the stall limit.
    assert main.stale_streams([dict(live, bytes_received=200)], 2 * limit + 10) == ["cam:output"]
    assert main.stale_streams([dict(live, ready=False, bytes_received=300)], 2 * limit + 11) == ["cam:not-ready"]


def test_audio_or_video_input_stopping_is_stale(monkeypatch):
    monkeypatch.setattr(main, "_stream_seen", {})
    limit = main.settings.video_stall_seconds
    now = 1000.0
    live = {"path": "cam", "ready": True, "bytes_received": 1, "audio": True,
            "video_seen": now, "audio_seen": now}
    assert main.stale_streams([live], now) == []
    # Video keeps flowing, audio stopped.
    assert main.stale_streams([dict(live, bytes_received=2, audio_seen=now - limit - 1)], now) == ["cam:audio"]
    assert main.stale_streams([dict(live, bytes_received=3, audio_seen=None)], now) == ["cam:audio"]
    assert main.stale_streams([dict(live, bytes_received=4, video_seen=now - limit - 1)], now) == ["cam:video"]
    # Video-only cameras are not judged on audio.
    assert main.stale_streams([dict(live, bytes_received=5, audio=False, audio_seen=None)], now) == []
