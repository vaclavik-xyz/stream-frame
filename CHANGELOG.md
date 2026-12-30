# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the versioning is
[semantic](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Changed
- **Automatic picture.** On a weak connection the picture now goes down to 720p and 30 frames a second when the
  bitrate is too low for more, and back up when the connection has recovered. The bitrate, lines and frame rate in the
  settings are the most it may use; the panel folds them away while the automatic is on.

### Fixed
- Short hiccups of the Wi-Fi were taken for a full connection, and a link that carried 3.3 Mbit/s was held at 1.
- A weak connection was overrun again every few seconds, a freeze each time. What it carries is remembered now, and
  going beyond it is tried less and less often.
- After choosing a lower bitrate on a weak connection the stream stayed at the lowest one for most of a minute.

## [0.3.0] - 2026-12-30

### Added
- **Installing with a double click.** `stream-frame-install.desktop` downloads the right package, checks and installs
  it, and shows the address and a code for the phone, in a window of its own. No terminal needed.
- **An icon in the menu**, "Stream Frame": is it running, who watches, turn it off or on, show the address, remove it.
- `scripts/uninstall.sh` takes away exactly what the installer brought.

### Changed
- An update that replaces a service file somebody had changed keeps the old one as `streamframe.service.before-update`.

### Fixed
- A registration of the capture layer from before 0.1.0 stayed next to the new one, and SteamVR loaded the layer
  twice. The installer puts it aside.

## [0.2.0] - 2026-12-30

Updating from 0.1.0:

- Run the installer and restart SteamVR once.
- Everybody can still watch, but changing settings now takes a paired device: open the settings of the page and
  press "show a code in the headset".
- Nothing is recorded any more until you switch the recording on in the settings.

### Added
- **A calm picture** (Steam Frame, flat view on the video chip). The view follows the head like a camera on
  a gimbal, keeps the horizon level and corrects the lens with its factory calibration, so straight things
  are straight. `--steady strong|soft|off`, `--level`, `--fov`, or "View" in the settings.
- **Pairing.** Everybody in the network may watch; changing settings, the microphone, recordings and the list of
  clips (`GET /clips`) take a device that was paired once. Press the button in the settings, read the six digits
  in the headset, type them in. The stream stands still while the code shows, because whatever is visible in
  the headset is in the stream too. The headset itself and whoever has the `--token` need no code;
  `--control open` keeps it as it was.
- **The headset rests when nobody wears it.** Ten minutes after it came off the head the stream stops, even with
  a television still showing it, and it is back by itself when somebody puts the headset on. The page has a
  button to see the picture anyway. `--unworn 0` turns it off. Works for the flat view on a Steam Frame.
- **The sound follows you to the headphones.** When SteamOS moves the sound to another device, the stream moves
  along within ten seconds. Before, it stayed silent until the next start.
- **The wearer's microphone**, mixed into the stream on request ("Sound" in the settings). Off by default, off
  again when the last viewer leaves, never remembered. The headset plays a sound when it goes on or off.
- Ready-made archives for arm64 and x86_64: installing needs no compiler any more.
- The player page can be driven without a mouse: the d-pad walks a selection across the toolbar,
  A presses, B steps back, up/down is volume, X clips. The 8BitDo Pro 2 on the Deck is seen twice
  (itself and Steam's virtual pad), so presses are latched per action, and the poll is
  paced by a worker because a throttled overlay tab loses quick taps between timer ticks.
- B is not bound on purpose — in Steam's overlay browser it closes the page — so stepping back sits
  on View / LB, and the d-pad walks the settings panel's fields while that panel is open.
- `deck-stream.sh start` now follows the session it is in: in Game Mode it opens the player page in
  Steam's own overlay browser (`steam://openurl/…`, HLS, no session switch), on the desktop it plays
  RTSP in mpv. `--browser` / `--mpv` force either route, and `status` reports which one is live by
  looking for the Deck's connection to port 8101.
- Brand mark, app icon, favicon and a 1200×630 social preview (`docs/img/brand/`). The mark is one
  continuous ribbon around the visor rim — vector, so it holds from 16 px to print.
- `/favicon.ico`, `/icon.svg` and `/apple-touch-icon.png` are served without a token, like `qr.js`:
  browsers and iOS request them unprompted, and a 401 there just leaves a blank tab icon.

### Changed
- **A new installation records nothing.** The service used to write the video (up to 20 GB) and the gaze file from
  the first day. Now recording starts when you switch it on in the settings. An update changes the service of
  an existing installation too: switch the recording on in the settings if you want it, and add `--gaze-csv` to
  the service for the gaze file. New recordings go to `~/streamframe-recordings`; those in `~/recordings` stay
  where they are, and nothing deletes them any more.
- The gaze file takes at most 200 MB together with the one before it (`--gaze-limit`), and a recording waits
  while less than 2 GB are left on the disk.
- Asking for `/status` no longer starts the encoder. `/status?watching=1` does what `/status` did.
- **The capture layer no longer slows the compositor.** Time inside its present call fell from 3.6 ms to
  0.06 ms per frame, and to nothing while nobody watches. It reads from cached memory, copies on a thread of
  its own and captures only the part that is shown. Needs one restart of SteamVR after the update; the new
  daemon also works with the old layer.
- **1080p** (`--height 1080`, or in the settings), from the compositor's full resolution.
- **The quality follows the connection.** Players report losses and freezes every second; the bitrate drops
  to what gets through and climbs back when the signal does. On the video chip it changes while running. The
  weakest live viewer decides, because there is one encode for everybody. `--no-adapt` or the switch in the
  settings turns it off.
- **"Watch on a phone"** in the toolbar (`p`) shows a QR code for the headset's Wi-Fi address, not only for
  its hotspot.
- Live video by default on every device, iPhones included, with sound at 53 ms from the headset to a laptop
  over Wi-Fi (241 ms and growing before). See [docs/latency.md](docs/latency.md).
- The Steam Frame's video chip encodes (`bin/sfenc`): 0.27 CPU cores instead of 1.45. x264 takes over where
  it cannot. `--encoder x264` turns it off.
- The player shows the real delay and the route, explains a fallback to HLS, and leaves HLS by itself.
- Everything stops 30 s after the last viewer instead of two minutes. A unit file from 0.1.0 may still set
  `STREAMFRAME_IDLE=120`; the installer replaces it.
- The installer takes one tested version of MediaMTX and checks it, instead of whatever is newest.
- HLS segments are 1 s long: 2-3 s behind instead of 6.
- The WebRTC handshake moved to `http://<host>:8101/whep`; port 8889 is on loopback now. Remove an old
  `--webrtc-url` / `STREAMFRAME_WEBRTC` that points at the headset: it is only for MediaMTX elsewhere. **Media needs port
  8189, UDP or TCP.**

### Security
- Only the headset itself can publish to MediaMTX. Anybody on the network could replace the picture.
- RTMP, SRT and MoQ listeners are off; they were open without being used.
- Other web sites can no longer read answers (the hotspot password among them) or change settings through
  a viewer's browser.

### Fixed
- The player page stayed black in browsers that forbid storage.
- A request that is not HTTP no longer fills the log with a traceback.
- A fresh install captured nothing: the layer waited for `VRSTREAM_CAP`, the installer set `STREAMFRAME_CAP`.
- A missing sound device stopped the picture as well.
- A capture ring that changed its size was fed to the encoder as noise.
- The last MP4 chunk could lose its index at shutdown.
- An encoder restart cost live viewers eight seconds; it is 0.3 s now.
- The controller poll kept one CPU core busy in every open player.
- On a phone, warnings and stats covered the toolbar.
- The capture layer read its on/off flag from `VRSTREAM_CAP_` — suffix concatenation on an empty
  suffix — so a unit exporting `VRSTREAM_CAP=1` was silently `capture=off`: no ring, no picture,
  no error. The bare name is now read as the bare name.

## [0.1.0] - 2026-11-01

First release. The tool does what it was written to do: a headset's picture and
sound on another screen, over the network, with no capture card.

### Added

- Sound in the browser. WebRTC carries Opus and drops AAC, so the audio tap is now
  encoded twice from one input: AAC for the HLS and MP4 outputs, Opus for the RTSP
  branch MediaMTX serves over WHEP. Each tee slave selects the pair it can mux.
- The player starts muted (browsers refuse to autoplay audio) and unmutes on the
  first tap anywhere; a speaker button and the `a` key toggle it, remembered across
  loads.
- A Vulkan implicit layer that hooks `vkQueuePresentKHR` and copies each presented
  frame into a three-slot shared-memory ring, downscaled to a configurable width.
- A dependency-free Python daemon that reads the ring and encodes it with ffmpeg
  into HLS (~6 s, any browser), RTSP through MediaMTX (<1 s, mpv/VLC) and MP4,
  all from a single encode.
- An optional AAC tap of the PipeWire/Pulse default sink monitor, so the headset's
  audio travels with the picture.
- Five picture layouts: `stereo`, `mono-flat` (one eye unwrapped to 16:9),
  `mono-flat-right`, `mono-round`, and `passthrough` for an already flat source.
  The crop follows the capture width, so a wider ring is a pure env change.
- A `--source` mode that runs without the layer, reading a SteamVR headset view.
- Runtime settings from the player page — bitrate, fps, layout, encoder threads,
  nice level, adaptive bitrate, recording — validated against fixed ranges and
  rolled back if the encoder does not come back up.
- Recording to MP4 next to the live stream in five-minute chunks, pruned oldest
  first once the directory passes a size limit.
- Clipping: `POST /api/clip` turns the last 30 seconds of HLS into one MP4
  without another encode. The dev server can cut clips too.
- Gaze: reads the eye-tracking sidecar, publishes it over SSE next to the
  picture, and records it as CSV keyed by wall clock. A standalone probe can be
  run on the headset before the daemon.
- A hotspot page that shows the headset's own access point as a QR code, so a
  phone can join without typing a password.
- `scripts/deck-stream.sh` for the Steam Deck: `start` switches to the desktop
  session and plays RTSP fullscreen, `stop` returns to Game Mode, `status` says
  what is running and how many readers the daemon has.
- A dev server that serves the page from a checkout and proxies the daemon, so
  the UI can be edited without reinstalling anything.
- A synthetic-ring end-to-end test: a Python writer fills the ring the way the
  layer does and the test asserts a playable HLS segment comes out the other end.
- Documentation: setup, the layer, the Deck, troubleshooting, prior art, and the
  measurements behind the tiling decision.

### Changed

- The project is called Stream Frame; the daemon is `server/streamframe.py`,
  units and temp paths follow the new name, and the old `vrstreamd.py` entry
  point still works as an alias.
- WebRTC names the Wi-Fi interface (`webrtcIPsFromInterfacesList: [wlan0]`)
  instead of an address, so a new DHCP lease no longer breaks the stream.
- The capture gate advances a deadline instead of comparing against the previous
  grab, which ran the stream at 40 fps against an 80 Hz compositor.
- Capture images stay linear after a probe showed tiling flips on 118 of 4096
  frames on this GPU.
- A pipeline that is already producing frames is trusted immediately, so a
  settings change returns in well under a second.
- `--audio` also takes a file or `lavfi:<graph>`, so the audio path can be
  exercised without a sound server (the end-to-end test uses a sine tone).

### Fixed

- ffmpeg is stopped by closing its stdin, so the last MP4 chunk is playable
  instead of truncated.
- Six bugs found in a review pass (ring teardown, seek behaviour in the clip
  builder, and settings that survived a failed restart).
- Three leaks found in a second pass (clip shelf, gaze reader, restart path).
- A layer whose `library_path` points at a missing `.so` is silently skipped by
  the Vulkan loader; troubleshooting now explains how to spot it in
  `/proc/<pid>/maps`.

[0.3.0]: https://github.com/vaclavik-xyz/stream-frame/releases/tag/v0.3.0
[0.2.0]: https://github.com/vaclavik-xyz/stream-frame/releases/tag/v0.2.0
[0.1.0]: https://github.com/vaclavik-xyz/stream-frame/releases/tag/v0.1.0
