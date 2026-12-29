# Architecture

Three processes, one frame path. Nothing on the VR side is modified — the compositor keeps presenting
to the headset exactly as before, and a Vulkan layer copies what it was going to present anyway.

```
 ┌──────────────┐   present()   ┌───────────────────────────────┐
 │  VR app      │──────────────▶│ vrcompositor (SteamVR)        │
 └──────────────┘               │  └─ libvrcap.so  (Vulkan layer)│
                                └───────────────┬───────────────┘
                        GPU blit → host-visible │  BGRA, 1440×1440 (per eye)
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

## The ring buffer (the only contract between C and Python)

The layer allocates `shm_open("/streamframe_frames")` sized `64 + 3 * (16 + w*h*4)`.

Header (64 B, little endian):

| offset | type | meaning |
|-------:|------|---------|
| 0  | u32 | width |
| 4  | u32 | height |
| 8  | u32 | slot size in bytes (`16 + w*h*4`) |
| 12 | u32 | active slot (informational) |

Each of the 3 slots:

| offset | type | meaning |
|-------:|------|---------|
| 0  | u64 | sequence number, written **last** with release semantics |
| 8  | u64 | reserved / timestamp |
| 16 | w*h*4 | BGRA pixels, tightly packed, top-down |

The writer memcpy's the pixels, then bumps the slot's sequence. A reader picks the slot with the
highest sequence, reads its pixels and keeps the sequence as a cursor — so it never blocks the
compositor and always gets the freshest frame instead of a backlog. If the reader stalls, frames are
simply overwritten: latency is bounded, frames are lost by design.

The layer does the copy on the GPU (`vkCmdBlitImage` into a `LINEAR` image, then a buffer copy into
host-visible memory) and paces itself with a fence, so a slow reader costs dropped frames, not stalls.
Roughly 1.5 % of compositor frame time at 1440×1440.

## Source modes

* `--source ring` (default) — the Vulkan layer's shared-memory ring: 1440×1440 per eye, BGRA, the only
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

Everything runs at `nice 10`, so a game wins every race for the CPU. 
**Bitrate.** `server/quality.py` decides how much of the wanted bitrate is used. Players report losses,
freezes and queueing every second; the weakest live viewer decides, because there is one encode for
everybody. A bad report cuts to a little under what got through, good ones raise it again, and a level that
failed is left alone for a while. The video chip takes the new value while running (`bitrate <n>` on
sfenc's stdin); x264 has to restart, a 0.3 s freeze, so it follows only real changes. When x264 itself
cannot keep up, the cut stays until the stream stops.

## Picture age (the truth about "is it live")

The HLS playlist keeps rolling from the last frames the encoder received, so a capture that stopped hours
ago still looks live. `FrameRing.latest()` therefore records when a frame was last handed to the encoder,
and `/status` publishes `picture.age` (seconds) plus `frozen` (age > 2 s). In `v4l2:` mode nothing in the
process sees frames directly, so the age is derived from the newest closed `.ts` segment — an upper bound
of about one `hls_time`, and labelled `source: "segment"` so nobody mistakes it for a measurement.

## Lifecycle

* **On demand.** Any HTTP request (page, playlist, segment, `/status`) sets a "wanted" flag; the
  supervisor starts ffmpeg. The VR box does no encoding when nobody watches.
* **Supervised.** If ffmpeg exits early, the supervisor restarts it with backoff (200 ms → 3 s) and keeps
  the same segment numbering, so a crash is a short freeze in the viewer, not a dead stream. Segment
  numbers only ever grow (a cached `live0.ts` must never come back with different bytes).
* **Idle stop.** After `--idle` seconds without HTTP traffic *and* with no RTSP/WebRTC readers
  (`/v3/paths/list`), the encoder is closed and its playlist and segments are deleted — a playlist that
  points at deleted segments is worse than a 404, and the next request wakes the encoder anyway.
* **Wake from RTSP.** MediaMTX `runOnDemand` pings `/wake` (unauthenticated, unlike `/status`) when a
  player connects to `rtsp://…/vr`, so a Deck with no browser open still gets a stream in a couple of
  seconds, token or no token.
* **Recovery hooks.** A compositor restart replaces the ring inode: whoever reads the ring notices and
  reopens it, or starts over if the size changed. A muxer that dies ends the session and both processes
  start again. If it died of its sound input, the picture goes on without it; the source is tried
  on the side after a minute, then at growing intervals, and the encoder restarts once when it works.
* **One daemon per machine.** A lock file prevents two instances from fighting over the same playlist;
  SIGTERM stops ffmpeg first and only then the HTTP server, off the `serve_forever()` thread.

## Latency

Measured, stage by stage, in [latency.md](latency.md).
