# Latency, measured

`scripts/latency_bench.py` paints the wall clock into synthetic frames as a block code, sends them through
the real daemon, MediaMTX and player page, and reads the code back from the video element. On two machines
the clock offset is measured first (fastest of forty round trips, so good to about half of `clock_rtt_ms`).
It starts at the capture ring and ends when the browser hands the frame to the screen: the compositor's
GPU copy (about one frame) before it and the display's own delay after it are not included.

## Steam Frame to a laptop over Wi-Fi, 720p60, 10 Mbit/s, 2026-12-29

| median, ms | headset and network | browser | total | growth | CPU cores |
|---|---|---|---|---|---|
| 0.1.0, WebRTC, silent | 33 | 34 | 67 | none | 1.4 |
| 0.1.0, WebRTC, sound on | 121 | 120 | **241** | +82 in 20 s | 1.4 |
| now, x264, sound on | 30 | 27 | 57 | none | 1.5 |
| now, video chip, sound on | 17 | 36 | **53** | none | 0.27 |
| now, HLS | | | 2033 | none | 0.27 |

0.1.0 over HLS took 6613 ms on one machine (now 2957 there); every iPhone got that, and so did any browser
whose first attempt at WebRTC failed.

Through a Tailscale relay, to a busy machine on another internet connection: 144 ms. 0.1.0 showed a black
page there and called it "in sync".

## Where the time went

1. **Numbered frames.** 55 frames a second marked as 60 made the video clock slow; the browser delayed
   everything to keep the sound in step, more every second.
2. **Picture waiting for sound** inside ffmpeg's muxer, and again in the browser. Both are gone: separate
   processes, and separate stream names in the page. Sound lands a few hundredths of a second later.
3. **A fixed 60 Hz tick** in the feeder: up to 16 ms until a new frame got its turn.
4. **HLS for everybody who did not need it**, and 2 s segments with three of them buffered.
