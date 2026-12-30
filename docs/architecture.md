# Architecture

Three processes, one frame path. Nothing on the VR side is modified — the compositor keeps presenting
to the headset exactly as before, and a Vulkan layer copies what it was going to present anyway.

```
 ┌──────────────┐   present()   ┌───────────────────────────────┐
 │  VR app      │──────────────▶│ vrcompositor (SteamVR)        │
 └──────────────┘               │  └─ libvrcap.so  (Vulkan layer)│
                                └───────────────┬───────────────┘
                        GPU blit → host-visible │  BGRA, only the part shown
                                                ▼
                                  /dev/shm/streamframe_frames  (3-slot ring)
                                                │  newest frame, no queue, no backpressure
                                                ▼
                                 ┌──────────────────────────────┐
                                 │ sfenc (video chip) or ffmpeg │──── H.264 copy ───┐
                                 └───────────────┬──────────────┘                   ▼
                                             RTP │                    ffmpeg muxer + sound (pulse)
                                                 ▼                       │ Opus RTP      │ HLS, MP4
                                     streamframe: rtsp_push ◀────────────┘               ▼
                                                 │ RTSP (loopback)              /tmp/streamframe-hls
                                                 ▼                                       │
                                            MediaMTX ──▶ WebRTC :8189, RTSP :8554   HTTP :8101
                                                 ▲                                       │
                                                 └── handshake via HTTP :8101/whep ── browser
```

## The two shared files (the only contract between C and Python)

**Request**, `/dev/shm/streamframe_want`, 64 bytes, written by the daemon (`server/capture_request.py`) and
read by the layer at every present: which part of the upright picture, how wide, how many frames a second,
and a sign of life twice a second. No viewers, or no sign of life for three seconds: the layer does nothing.
What each layout needs is worked out in `server/view.py`. The flat view needs a quarter of one eye.

**Ring**, `/dev/shm/streamframe_frames`, `64 + 3 * (16 + w*h*4)` bytes, written by the layer. Header:

| offset | type | meaning |
|-------:|------|---------|
| 0, 4 | u32 | width, height; the width is written last and makes the header valid |
| 8 | u32 | slot size in bytes (`16 + w*h*4`) |
| 16 | u32 | version, 2 |
| 20 | u32 | number of the request this ring answers |
| 24 | 4 × f32 | part of the whole picture that the frames show |
| 40, 44 | u32 | size of the compositor's picture |

Each of the 3 slots:

| offset | type | meaning |
|-------:|------|---------|
| 0 | u64 | sequence number; 0 while the pixels change, written **last** with release semantics |
| 8 | u64 | when the compositor presented it, `CLOCK_MONOTONIC` in ns |
| 16 | w*h*4 | BGRA pixels, tightly packed, top-down |

A reader picks the slot with the highest sequence, reads, and checks that the sequence did not move. Nobody
blocks anybody; a slow reader loses frames. A new request that changes the size or the part makes a new
file, so a reader that watches the inode never sees two kinds of frame in one ring.

## What the layer costs its host

It runs inside the compositor, on the thread that shows the picture. On present it records one blit and
submits it; a thread of its own waits for the GPU and copies the pixels. Measured on the Steam Frame
outside SteamVR with `layer/test_present.c`, 4320×2160 at 80 Hz, time spent in `vkQueuePresentKHR`:

| | median | 95 % | max |
|---|---|---|---|
| no capture | 0.02 ms | 0.06 ms | 0.12 ms |
| layer in 0.1.0 | 3.60 ms | 7.77 ms | 19.2 ms |
| this layer | 0.06 ms | 0.14 ms | 3.7 ms, the first frame |

Two things made the old one expensive: it read each frame from uncached memory (3 ms for 7 MB; the cached
type takes 0.15 ms), and it did so on the compositor's own thread, viewers or not.

## Source modes

* `--source ring` (default) — the Vulkan layer's shared-memory ring: up to 2160×2160 per eye, BGRA, the only
  mode that gives full resolution, and the only one that needs the layer installed and the compositor
  restarted once.
* `--source v4l2:/dev/video99` — SteamVR's `steamvr-v4l2cam` service copies the composited headset view
  into a v4l2loopback node; ffmpeg opens it directly, so there is no feeder thread, no shm parsing and
  nothing to install. Half the per-eye resolution (960×1080), already flat, and it exists only while
  SteamVR runs.

The daemon behaves the same in both modes (on demand, supervised, idle stop, HLS and WebRTC); only the
`fps` metric comes from a different place — sampled from the ring, or read from ffmpeg's `-progress` file.

## Gaze (optional, orthogonal to the source)

A second reader thread polls `/dev/shm/eye-server.mmap` — the eye server's own record — using the
sequence counter as a seqlock, keeps the latest sample and a short history, and stamps it with a
`time.monotonic()` value taken on the same clock as everything else in the daemon. It never touches the
encoder: `/gaze` and `/gaze.sse` are read-only views served by the same HTTP thread pool, so a broken eye
server costs a reticle, never the stream. If the file disappears (SteamVR restart) the reader re-opens by
inode rather than holding an unlinked mapping.

## Encoder

Two processes, one encode:

1. **Video.** `bin/sfenc` where the machine has a V4L2 H.264 encoder it can use, ffmpeg with x264
   everywhere else. It sends RTP to a loopback port and a copy of the same H.264 to the second process.
   It knows nothing about sound or files, so nothing about them can delay it.
2. **Muxer.** ffmpeg with `-c:v copy`: adds the sound, writes HLS and the optional MP4 chunks, and sends
   Opus to a second loopback port.

`server/rtsp_push.py` forwards both ports to MediaMTX as one RTSP session. It outlives the encoder and
MediaMTX alike, and joins the RTP of consecutive encoder processes into one stream.

Why not one ffmpeg with `-f tee`, as it used to be: a muxer with picture and sound holds each video packet
until the sound next to it has arrived. The options that should limit that did not (measured), and a slow
reader on one output held up the others.

**Time.** Frames are stamped with the clock when they are picked up, never numbered. Numbering them at a
nominal 60 fps while 55 arrived made the video clock slow, and browsers hide a slow clock by delaying
everything. Sound counts from the same epoch. Keyframes are forced twice a second by the clock, so
segments keep their length while the picture stands still (ten repeated frames a second).

**sfenc** reads the ring read-only, converts the eye to NV12 through a lookup table with the same projection
as ffmpeg's `v360`, and drives the encoder through V4L2 (`h264_v4l2m2m` in ffmpeg 8.0.1 crashes on the iris
driver). From picking a frame up to its last packet: about 5 ms. If it exits with an error within ten
seconds, the daemon uses x264 until it is restarted.

**The calm picture.** The table above treats the panel as an ideal fisheye that looks straight ahead. It is
not: on a Steam Frame each panel is turned by some 11 degrees and points 5 degrees down and outwards. So on
the video chip the flat view is worked out anew for every frame, in `native/steady.h`:

- `bin/sfpose` is a background client of SteamVR. It writes the head's orientation, 500 times a second and
  as predicted for the moment a frame lights up, and what the lens does (`ComputeDistortion`) to
  `/dev/shm/streamframe_pose`. It runs only while the flat view is encoded.
- How the panels are mounted comes from the factory calibration in `/persist/device_config.json`
  (`server/headpose.py`), because OpenVR reports them as straight. No calibration, no OpenVR library or an
  unknown interface: the table is used as before.
- A soft spring follows the head, stiffer the further it is behind, and never leaves what the lens shows.

SteamVR's clients share locks with its server, and one that is killed while it holds one can take SteamVR
down. That is why this is a program of its own and why it is only ever asked to stop, never killed.

Everything runs at `nice 10`, so a game wins every race for the CPU. 
**Bitrate.** `server/quality.py` decides how much of the wanted bitrate is used. Players report losses,
freezes and queueing every second; the weakest live viewer decides, because there is one encode for
everybody. A bad report cuts to a little under what got through, good ones raise it again, and a level that
failed is left alone for a while, longer each time it fails again (15 s to 3 min). A Wi-Fi hiccup is not a full
link: trouble at a bitrate that went well before, and that passes by itself, gives the bitrate back at once and never
pushes it below 2.5 Mbit/s. When next to nothing arrived the Wi-Fi stood still, and when all of it arrived it only
jerked; neither says what the link carries, unless it jerks four times in 15 s. Every cut is in the log with its reason (`journalctl --user -u streamframe
| grep connection:`). `tests/test_quality.py` has a simulated link to try changes of these rules on. The video chip takes the new value while running (`bitrate <n>` on
sfenc's stdin); x264 has to restart, a 0.3 s freeze, so it follows only real changes. When x264 itself
cannot keep up, the cut stays until the stream stops.

**Size.** With `adapt` the bitrate, lines and frame rate of the settings are the most it may use. When the bitrate
that is left is too little for them (under 0.05 bits per pixel) the encoder starts over one or two steps lower:
1080p60, 720p60, 720p30. It comes back up one step at a time, once the bitrate has been enough for ten seconds, and
waits longer after each step up that did not last. Every step is a blink of about a second and a new recording
chunk. A `v4l2:` source keeps its size.

## Picture age (the truth about "is it live")

The HLS playlist keeps rolling from the last frames the encoder received, so a capture that stopped hours
ago still looks live. `FrameRing.latest()` therefore records when a frame was last handed to the encoder,
and `/status` publishes `picture.age` (seconds) plus `frozen` (age > 2 s). In `v4l2:` mode nothing in the
process sees frames directly, so the age is derived from the newest closed `.ts` segment — an upper bound
of about one `hls_time`, and labelled `source: "segment"` so nobody mistakes it for a measurement.

## Lifecycle

* **On demand.** The page, the playlist, a segment, the WebRTC handshake and `/status?watching=1`, which
  the open page asks for, set a "wanted" flag; the supervisor starts the encoder. Other requests wake nothing,
  a plain `/status` among them, so a monitoring tool may ask as often as it likes. The VR box does no
  encoding when nobody watches.
* **Supervised.** If ffmpeg exits early, the supervisor restarts it with backoff (200 ms → 3 s) and keeps
  the same segment numbering, so a crash is a short freeze in the viewer, not a dead stream. Segment
  numbers only ever grow (a cached `live0.ts` must never come back with different bytes).
* **Idle stop.** After `--idle` seconds without such a request *and* with no RTSP/WebRTC readers
  (`/v3/paths/list`), the encoder is closed and its playlist and segments are deleted — a playlist that
  points at deleted segments is worse than a 404, and the next request wakes the encoder anyway.
* **Nobody wears it.** `server/rest.py` stops the stream after `--unworn` seconds off the head, viewers or not.
  sfpose passes on what SteamVR says about the proximity sensor and goes on running, so the stream starts again
  within a second or two of the headset being worn. Players that reconnect by themselves, RTSP ones through
  `/wake` included, do not wake it. Opening the page does, and so does `/status?watching=1&person=1`. Only the flat view through the real lens runs
  sfpose, so nothing rests with the other layouts.
* **Wake from RTSP.** MediaMTX `runOnDemand` pings `/wake` (unauthenticated, unlike `/status`) when a
  player connects to `rtsp://…/vr`, so a Deck with no browser open still gets a stream in a couple of
  seconds, token or no token. Not while the stream rests, see above.
* **Recovery hooks.** A compositor restart replaces the ring inode: whoever reads the ring notices and
  reopens it, or starts over if the size changed. A muxer that dies ends the session and both processes
  start again. If it died of its sound input, the picture goes on without it; the source is tried
  on the side after a minute, then at growing intervals, and the encoder restarts once when it works. The
  same goes for a video chip that failed: x264 takes over, and the chip is asked again after a minute.
* **Starting over.** Sound that moves to other headphones and a system clock that gets set (both picture and
  sound are stamped with it) end the session, and the next one takes them in: a freeze of a third of a second.
* **One daemon per machine.** A lock file prevents two instances from fighting over the same playlist;
  SIGTERM stops ffmpeg first and only then the HTTP server, off the `serve_forever()` thread.

## Latency

Measured, stage by stage, in [latency.md](latency.md).
