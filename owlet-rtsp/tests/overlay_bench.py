"""Offline overlay comparison. Run from owlet-rtsp with python tests/overlay_bench.py."""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.sources import overlay_video_args  # noqa: E402


def run(*args, **kwargs):
    return subprocess.check_output(args, timeout=90, **kwargs)


def packets(path):
    return json.loads(run("ffprobe", "-v", "error", "-show_packets",
                          "-show_entries", "packet=stream_index,pts_time,data_hash",
                          "-show_data_hash", "sha256", "-of", "json", path))["packets"]


def audio(rows):
    return [(p["pts_time"], p["data_hash"]) for p in rows if p["stream_index"] == 1]


def bench(folder):
    src = folder / "input.nut"
    run("ffmpeg", "-v", "error", "-f", "lavfi", "-i",
        "testsrc2=size=1920x1080:rate=15:duration=5", "-f", "lavfi", "-i",
        "anullsrc=r=48000:cl=stereo:d=5", "-vf",
        "settb=1/90000,setpts='N*6000+mod(N,2)*4800'",
        "-fps_mode", "passthrough", "-enc_time_base:v", "1/90000",
        "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
        "-c:a", "aac", "-output_ts_offset", "1766000000.32", "-f", "nut", src)
    reference = audio(packets(src))
    assert reference
    os.environ["OWLET_OVERLAY"] = "1"
    for mode in ("baseline", "control", "A", "B", "C"):
        os.environ["OWLET_OVERLAY_VARIANT"] = mode
        out = folder / (mode + ".nut")
        args = overlay_video_args()
        with src.open("rb") as stream:
            run("ffmpeg", "-v", "error", "-copyts", "-probesize", "262144",
                "-analyzeduration", "500000", "-threads", "1", "-f", "nut",
                "-i", "pipe:0", "-map", "0:v:0", "-map", "0:a?", *args,
                "-c:a", "copy", "-f", "nut", out, stdin=stream)
        rows = packets(out)
        assert audio(rows) == reference, mode
        pts = [float(p["pts_time"]) for p in rows if p["stream_index"] == 0]
        assert 73 <= len(pts) <= 76, mode
        delta = [(b - a) * 1000 for a, b in zip(pts, pts[1:])]
        assert min(delta) > 0
        if mode in ("A", "C"):
            assert max(abs(d - 1000 / 15) for d in delta) < 0.05
        else:
            assert max(delta) - min(delta) > 90
        trace = run("ffmpeg", "-i", out, "-an", "-c:v", "copy", "-bsf:v",
                    "trace_headers", "-f", "null", "-", stderr=subprocess.STDOUT)
        slices = trace.count(b"first_mb_in_slice")
        assert slices >= len(pts)
        if mode in ("B", "C"):
            assert slices == len(pts)
        run("ffmpeg", "-v", "error", "-xerror", "-i", out, "-f", "null", "-")
        print(f"{mode}: {len(pts)} frames, {min(delta):.3f}..{max(delta):.3f} ms, "
              f"{slices / len(pts):.1f} slices/frame, AAC payloads and PTS match")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        bench(Path(tmp))
