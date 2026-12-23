# V2.3.5 Protect iOS playback trials

Experimental branch based on overlay 1c3695b. Production V2.2 is the rollback image. No live camera or Protect validation yet.

One build contains all experiments. Pass both environment variables into the bridge container. OWLET_OVERLAY=1 selects the two-stage path. OWLET_OVERLAY_VARIANT selects one row below. Leaving the variant unset preserves V2.3.4. With overlay disabled the bridge still copies video directly.

| Variant | Text | Timing | Encoder |
| --- | --- | --- | --- |
| baseline | yes | incoming | existing |
| control | no | incoming | existing |
| A | yes | fps=15:round=near before drawtext | existing |
| B | yes | incoming | sliced-threads=0:slices=1 |
| C | yes | normalized as A | single slice as B |

Keep copyts and the shared time origin. A and C may drop or duplicate frames to reach 15 fps. A large input timestamp discontinuity deserves a separate bench test. B and C may add frame-thread latency. Compare actual slice counts on the Pi.

## Offline first

From owlet-rtsp with project dependencies, FFmpeg with libx264 and drawtext, and ffprobe:

    python -m pytest -q tests/test_overlay.py
    python tests/overlay_bench.py

The bench substitutes NUT for RTSP output, using five seconds of synthetic 1080p video with deliberately alternating frame intervals, absolute timestamps and silent AAC. It checks decode, cadence, slice counts and AAC payload hashes and timestamps. Run on the target FFmpeg version too. This does not exercise MediaMTX, Protect, the phone or real A/V sync.

## Controlled live comparison

Use an independent monitor during the window. Save the working image ID and compose file. Keep one live camera session, the same Protect adoption, phone, network and quality setting. Recreate only the bridge between trials. Confirm the selected variable inside the container. A healthy publisher alone does not confirm iOS playback.

1. Establish working V2.2 playback. Try control first. If it fails, the text itself is unnecessary to trigger the issue. If it works, compare baseline in the same window.
2. Try A, then B independently. Use C to test the combination. Restore V2.2 immediately if monitoring is needed or the publisher fails.
3. Log Protect web, iOS live and recorded playback separately. Check moving video for 60 s and reopen three times. Record app version, quality, time to black, 503s, CPU, latency and clap sync. Check a successful candidate over a longer session.
4. If all fail, compare actual SDP and H.264 headers at the relay and test the same relay stream in another iOS player. Do not open another camera session. Keep credentials and private footage out of reports.
5. After trials restore the saved V2.2 image and compose, then confirm moving video and audio in Protect. Turning off the overlay alone does not restore the original image.
