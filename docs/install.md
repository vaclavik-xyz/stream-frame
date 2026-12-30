# Install

Tested on a Steam Frame (SteamOS, ARM64) and on x86_64 Linux with SteamVR. Requirements:

- Python 3.9+ (no third-party packages)
- `ffmpeg` with libx264
- only to build from source: a C compiler, `make` and Vulkan headers (`vulkan/vulkan.h`, `vulkan/vk_layer.h`)
- SteamVR/SteamVR-compatible compositor **started by systemd** (`steamvr.service`), so the layer can be
  enabled through a drop-in

## With a double click

1. Open the desktop of the headset, and in its browser the
   [newest release](https://github.com/vaclavik-xyz/stream-frame/releases/latest).
2. Download `stream-frame-install.desktop`. Some browsers call it dangerous, because it starts a program: keep it.
   If the name ends in `.download`, remove that ending.
3. Double-click it in the folder of the downloads, then "Execute" and "Continue".

It downloads the package for the machine, checks it, installs it, and shows the address and a code for a phone. At
the end it asks before it restarts SteamVR. Running it again later installs the newest version.

"Stream Frame" in the menu of the desktop tells whether it runs and who watches, turns it off and on, shows the
address again and removes it. (`scripts/window.py` and `scripts/ui/Main.qml`, drawn by the `qml6` of Plasma. A
desktop without it gets the same questions as plain kdialog or zenity windows, `scripts/app.py`.)

## One shot

Download the archive for your machine from the
[releases page](https://github.com/vaclavik-xyz/stream-frame/releases): `linux-arm64` for a Steam Frame,
`linux-amd64` for a PC. Nothing gets compiled.

```bash
sha256sum -c stream-frame-*.tar.gz.sha256      # optional
tar xzf stream-frame-*.tar.gz && cd stream-frame-*/
./scripts/install.sh              # add --dry-run to see the plan first
```

From a checkout the same script builds everything first. To update, run it again from the newer version and
restart SteamVR once.

The script installs everything into `~/stream-frame`, registers the layer manifest in
`~/.local/share/vulkan/implicit_layer.d/streamframe.json`, writes
`~/.config/systemd/user/steamvr.service.d/50-streamframe.conf` to switch capture on, downloads MediaMTX for
your architecture, installs both user units and enables them.

Then restart SteamVR once (the compositor picks the layer up at start), put the headset on, and open
`http://<host>:8101/`.

## Manual

```bash
make layer                                     # → build/libvrcap.so
install -Dm755 build/libvrcap.so      ~/stream-frame/layer/libvrcap.so
install -Dm644 layer/vrcap_layer.json ~/.local/share/vulkan/implicit_layer.d/streamframe.json
# edit library_path in that JSON if you did not use the installer (it is relative by default)
install -Dm755 server/streamframe.py  ~/stream-frame/server/streamframe.py
install -Dm644 server/settings.py     ~/stream-frame/server/settings.py   # imported by the daemon
install -Dm644 server/gaze.py         ~/stream-frame/server/gaze.py       # imported by the daemon
install -Dm644 server/vrstreamd.py    ~/stream-frame/server/vrstreamd.py  # only for units that still say vrstreamd
install -Dm644 server/web/index.html  ~/stream-frame/server/web/index.html
install -Dm644 systemd/*.service      ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now streamframe.service   # + mediamtx.service for the low-latency path
```

### Switching capture on/off inside SteamVR

Capture is opt-in through the environment of the compositor:

```ini
# ~/.config/systemd/user/steamvr.service.d/50-streamframe.conf
[Service]
Environment=STREAMFRAME_CAP=1
Environment=STREAMFRAME_CAP_W=1440      # these two count only until a daemon asks for something:
Environment=STREAMFRAME_CAP_FPS=60      # it knows what the viewers watch
Environment=STREAMFRAME_CAP_SHM=/streamframe_frames
```

`STREAMFRAME_CAP=1` is what the Vulkan loader looks for before it loads the layer at all. A drop-in that
only sets the old `VRSTREAM_CAP=1` works with the old manifest, not with the one installed now.

`scripts/capture-off.sh` flips `STREAMFRAME_CAP_OFF=1` and stops the streamer without touching a running
VR session. `DISABLE_GAMESCOPE_WSI=1` is sometimes needed in the same drop-in when gamescope and the
layer fight over presentation — add it only if you see a black capture.

## Running the server

```bash
python3 server/streamframe.py --port 8101 --bitrate 4M --layout mono-flat
python3 server/streamframe.py --help
```

Useful flags: `--rtsp-url ''` (HLS only), `--token <secret>` (require a token on every route except
`/healthz`), `--encoder x264` (never use the video chip), `--allow-host <name>` (when the page is opened
under a name of your own, e.g. behind a reverse proxy), `--webrtc-url` (MediaMTX on another machine),
`--height 1080` (sharper, for the video chip), `--capture-width` (pixels across both eyes for x264),
`--hls-time`, `--hls-window`, `--idle`, `--vf` (raw ffmpeg filter chain), `-v`.

## Verify

```bash
./scripts/smoke-test.sh <host> 8101
```

## Uninstall

Open "Stream Frame" in the menu of the desktop and choose "Remove Stream Frame", or:

```bash
~/stream-frame/scripts/uninstall.sh              # --settings: the settings and paired devices as well
```

Recordings stay, and so does everything in `~/stream-frame` that the installer did not put there. SteamVR lets go
of the layer when it starts the next time.

## Exposure and security

By default the page is reachable by anyone who can route to the port. On a home LAN behind NAT that is
usually what you want; on a shared or tunnelled network start it with `--token` (or `STREAMFRAME_TOKEN`),
which requires `?token=…`, a bearer header, or the cookie the page sets on first load.

There is no input path and no control channel: the stream is read-only by construction.

## Without the Vulkan layer

If you would rather not install a layer, point the daemon at SteamVR's own headset-view node — no restart,
nothing to uninstall, half the per-eye resolution:

```bash
mkdir -p ~/.config/systemd/user/streamframe.service.d
printf '[Service]\nEnvironment=STREAMFRAME_SOURCE=v4l2:/dev/video99\n' \
  > ~/.config/systemd/user/streamframe.service.d/20-source.conf
systemctl --user daemon-reload && systemctl --user restart streamframe.service
```

Skip `scripts/install.sh`'s layer registration in that case; only the daemon, ffmpeg and (optionally)
MediaMTX are needed.

## Sound (optional)

The layer only sees the present queue, which carries no audio, so sound comes from a second tap: the
PipeWire/Pulse **monitor** of the sink the machine plays into. Off by default — a stream that suddenly
requests a capture device is a worse surprise than a silent one.

```bash
pactl list short sinks                      # find the sink the headset/app plays into
mkdir -p ~/.config/systemd/user/streamframe.service.d
printf '[Service]\nEnvironment=STREAMFRAME_AUDIO=auto\n' \
  > ~/.config/systemd/user/streamframe.service.d/20-audio.conf
systemctl --user daemon-reload && systemctl --user restart streamframe.service
```

`auto` means `<default sink>.monitor` and is resolved at every encoder start, so it follows the sink as
long as the default is the right one. When the headset moves the default elsewhere, pin it instead:
`Environment=STREAMFRAME_AUDIO=<sink>.monitor`. For a manual run the same value works as `--audio`.

HLS and recordings carry AAC, WebRTC and RTSP carry Opus. A sound device that fails costs the sound, not
the picture: the daemon goes on without it and tries again after a minute, then at growing intervals.
