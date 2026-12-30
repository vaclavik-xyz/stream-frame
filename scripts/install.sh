#!/usr/bin/env bash
# Install Stream Frame on a Linux box running SteamVR (Steam Frame / any PC VR).
#   ./scripts/install.sh                 # full install into ~/stream-frame
#   ./scripts/install.sh --dry-run       # show what would happen
#   ./scripts/install.sh --no-mediamtx   # HLS only, no RTSP/WebRTC
set -euo pipefail

PREFIX="${HOME}/stream-frame"
PORT=8101
WITH_MEDIAMTX=1
DRY=0
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --prefix) PREFIX="$2"; shift 2 ;;
    --port)   PORT="$2"; shift 2 ;;
    --no-mediamtx) WITH_MEDIAMTX=0; shift ;;
    --dry-run) DRY=1; shift ;;
    -h|--help) sed -n '2,6p' "$0"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done

run() { if [[ $DRY -eq 1 ]]; then echo "  + $*"; else "$@"; fi; }
say() { echo "==> $*"; }
# sed replacement has to survive '&', '|' and backslashes in a user-supplied --prefix
esc() { printf '%s' "$1" | sed 's/[&|\\]/\\&/g'; }
PYTHON_BIN="$(command -v python3 || true)"

# The version everything was measured with. "Latest" would let somebody else's release break this install.
# To update: change both, from checksums.sha256 of the release, and run scripts/latency_bench.py.
MTX_VERSION=v1.21.3
declare -A MTX_SHA256=(
  [arm64]=27f038237cb5f77a724f6afc58eca2798f2bc4edf9989895631a80eeb41a4fe2
  [amd64]=0a2ea7eba96023631efa1bea7804823a9145b043b6646a8a05798d4ac24ed635
)

# A downloaded package brings its binaries; a checkout builds them.
NEED="python3 ffmpeg cc make curl"
if [[ -f "$REPO/PREBUILT" ]]; then
  NEED="python3 ffmpeg curl"
  BUILT_FOR="$(sed -n 's/^arch=//p' "$REPO/PREBUILT")"
  if [[ "$BUILT_FOR" != "$(uname -m)" ]]; then
    echo "this package is for $BUILT_FOR, and this machine is $(uname -m): download the other one" >&2
    exit 1
  fi
fi

say "checking prerequisites"
missing=0
for bin in $NEED; do
  if ! command -v "$bin" >/dev/null 2>&1; then
    echo "  missing: $bin" >&2; missing=1
  fi
done
[[ $missing -eq 0 ]] || { echo "install the packages above and re-run" >&2; exit 1; }

if [[ -f "$REPO/PREBUILT" ]]; then
  say "using the binaries of this package ($(sed -n 's/^version=//p' "$REPO/PREBUILT"))"
else
  say "building the Vulkan layer"
  run make -C "$REPO" layer
  say "building the hardware encoder helper"
  run make -C "$REPO" sfpose || echo "  ! sfpose not built — the picture will move with every tremble of the head" >&2
  run make -C "$REPO" sfcode || echo "  ! sfcode not built — pairing codes cannot be shown in the headset" >&2
  run make -C "$REPO" sfenc || echo "  ! not built — the CPU will encode instead, at about ten times the cost" >&2
fi

say "installing to $PREFIX"
run install -d "$PREFIX/bin" "$PREFIX/layer" "$PREFIX/config" "$PREFIX/server/web"
# The same layer again stays the same file: a compositor that has it loaded can then be seen to have the right one
# (scripts/app.py), and nobody is asked to restart SteamVR for nothing
cmp -s "$REPO/build/libvrcap.so" "$PREFIX/layer/libvrcap.so" ||
  run install -m 755 "$REPO/build/libvrcap.so"    "$PREFIX/layer/libvrcap.so"
for tool in sfenc sfpose sfcode; do
  if [[ $DRY -eq 1 || -f "$REPO/build/$tool" ]]; then
    run install -m 755 "$REPO/build/$tool"        "$PREFIX/bin/$tool"
  fi
done
run install -m 755 "$REPO/server/streamframe.py"  "$PREFIX/server/streamframe.py"
run install -m 644 "$REPO/server/settings.py"     "$PREFIX/server/settings.py"
run install -m 644 "$REPO/server/gaze.py"         "$PREFIX/server/gaze.py"
run install -m 644 "$REPO/server/hotspot.py"      "$PREFIX/server/hotspot.py"
run install -m 644 "$REPO/server/clip.py"         "$PREFIX/server/clip.py"
run install -m 644 "$REPO/server/network.py"      "$PREFIX/server/network.py"
run install -m 644 "$REPO/server/quality.py"      "$PREFIX/server/quality.py"
run install -m 644 "$REPO/server/view.py"         "$PREFIX/server/view.py"
run install -m 644 "$REPO/server/headpose.py"     "$PREFIX/server/headpose.py"
run install -m 644 "$REPO/server/pairing.py"      "$PREFIX/server/pairing.py"
run install -m 644 "$REPO/server/rest.py"         "$PREFIX/server/rest.py"
run install -m 644 "$REPO/server/capture_request.py" "$PREFIX/server/capture_request.py"
run install -m 644 "$REPO/server/rtsp_push.py"    "$PREFIX/server/rtsp_push.py"
run install -m 644 "$REPO/server/vrstreamd.py"    "$PREFIX/server/vrstreamd.py"
run install -m 644 "$REPO/server/web/index.html"  "$PREFIX/server/web/index.html"
run install -m 644 "$REPO/server/web/qr.js"       "$PREFIX/server/web/qr.js"
for icon in favicon.ico icon.svg apple-touch-icon.png; do
  run install -m 644 "$REPO/server/web/$icon"     "$PREFIX/server/web/$icon"
done
run install -m 644 "$REPO/config/mediamtx.yml"    "$PREFIX/config/mediamtx.yml"
run install -d "$PREFIX/scripts"
run install -m 755 "$REPO/scripts/smoke-test.sh"  "$PREFIX/scripts/smoke-test.sh"
run install -m 755 "$REPO/scripts/app.py"         "$PREFIX/scripts/app.py"
run install -m 644 "$REPO/scripts/qrpng.py"       "$PREFIX/scripts/qrpng.py"
run install -m 644 "$REPO/scripts/window.py"      "$PREFIX/scripts/window.py"
run install -d "$PREFIX/scripts/ui"
run install -m 644 "$REPO/scripts/ui/Main.qml"    "$PREFIX/scripts/ui/Main.qml"
run install -m 755 "$REPO/scripts/uninstall.sh"   "$PREFIX/scripts/uninstall.sh"
if [[ $DRY -eq 0 ]]; then
  # what uninstall.sh may take away again: people keep their own things in this folder too
  { printf '%s\n' bin/{sfenc,sfpose,sfcode,mediamtx} layer/libvrcap.so config/mediamtx.yml \
      scripts/{smoke-test.sh,app.py,window.py,ui/Main.qml,qrpng.py,uninstall.sh}
    (cd "$REPO" && printf '%s\n' server/*.py server/web/*); } > "$PREFIX/installed-files"
fi

say "adding the icon to the menu"
APPS="${HOME}/.local/share/applications"
run install -d "$APPS"
if [[ $DRY -eq 1 ]]; then echo "  + write $APPS/stream-frame.desktop"
else sed "s|@PREFIX@|$(esc "$PREFIX")|g" "$REPO/config/stream-frame.desktop" > "$APPS/stream-frame.desktop"; fi

say "registering the layer with the Vulkan loader"
MANIFEST_DIR="${HOME}/.local/share/vulkan/implicit_layer.d"
run install -d "$MANIFEST_DIR"
# A registration from before the first release has another name for the same thing. With both, SteamVR's compositor
# loads the layer twice, and the two write into one memory. Nobody reads a warning about that, so put it aside.
for old in "$MANIFEST_DIR"/*.json; do
  [[ "$old" != "$MANIFEST_DIR/streamframe.json" ]] && grep -qs 'libvrcap[0-9]*\.so' "$old" || continue
  aside="$old.replaced"
  [[ -e "$aside" ]] && aside="$old.replaced-$(date +%s)"
  echo "  an older registration of the layer goes aside: $aside"
  run mv "$old" "$aside"
done
if [[ $DRY -eq 1 ]]; then
  echo "  + sed library_path -> $PREFIX/layer/libvrcap.so into $MANIFEST_DIR/streamframe.json"
else
  sed "s|\"\./libvrcap\.so\"|\"${PREFIX}/layer/libvrcap.so\"|" \
      "$REPO/layer/vrcap_layer.json" > "$MANIFEST_DIR/streamframe.json"
fi

say "enabling capture inside SteamVR"
DROPIN="${HOME}/.config/systemd/user/steamvr.service.d"
run install -d "$DROPIN"
if [[ $DRY -eq 1 ]]; then
  echo "  + write 50-streamframe.conf (STREAMFRAME_CAP=1, STREAMFRAME_CAP_W=1440, STREAMFRAME_CAP_FPS=60)"
else
  cat > "$DROPIN/50-streamframe.conf" <<EOF
[Service]
Environment=STREAMFRAME_CAP=1
Environment=STREAMFRAME_CAP_W=1440
Environment=STREAMFRAME_CAP_FPS=60
Environment=STREAMFRAME_CAP_SHM=/streamframe_frames
EOF
fi

# a kill switch written by an older capture-off.sh uses the old name; it has to stay a kill switch
OFF="$DROPIN/99-streamframe-off.conf"
if [[ -f "$OFF" ]] && ! grep -q '=STREAMFRAME_CAP_OFF=1' "$OFF"; then
  if [[ $DRY -eq 1 ]]; then echo "  + add STREAMFRAME_CAP_OFF=1 to $OFF"
  else echo 'Environment=STREAMFRAME_CAP_OFF=1' >> "$OFF"; fi
fi
[[ -f "$OFF" ]] && echo "  ! capture is switched off by $OFF — remove that file to see a picture"

if [[ $WITH_MEDIAMTX -eq 1 ]]; then
  say "fetching MediaMTX (RTSP/WebRTC fan-out)"
  case "$(uname -m)" in
    aarch64|arm64) ARCH=arm64 ;;
    x86_64|amd64)  ARCH=amd64 ;;
    *) echo "  unsupported arch $(uname -m)" >&2; ARCH="" ;;
  esac
  if [[ "$("$PREFIX/bin/mediamtx" --version 2>/dev/null || true)" == "$MTX_VERSION" ]]; then
    echo "  $MTX_VERSION is already here"
  elif [[ -n "$ARCH" ]]; then
    URL="https://github.com/bluenviron/mediamtx/releases/download/$MTX_VERSION/mediamtx_${MTX_VERSION}_linux_$ARCH.tar.gz"
    if [[ $DRY -eq 1 ]]; then
      echo "  + download $URL, check its sha256, install it"
    else
      TMP="$(mktemp -d)"
      # nothing half-downloaded or altered gets installed, and a failure leaves an older copy in place
      if curl -fsSL "$URL" -o "$TMP/mediamtx.tgz" &&
         echo "${MTX_SHA256[$ARCH]}  $TMP/mediamtx.tgz" | sha256sum -c --status -; then
        tar xzf "$TMP/mediamtx.tgz" -C "$TMP" mediamtx
        install -m 755 "$TMP/mediamtx" "$PREFIX/bin/mediamtx"
      else
        echo "  ! MediaMTX $MTX_VERSION could not be downloaded, or is not the file it should be" >&2
      fi
      rm -rf "$TMP"
    fi
  fi
  if [[ $DRY -eq 0 && ! -x "$PREFIX/bin/mediamtx" ]]; then
    echo "  ! no MediaMTX: the picture will be 2-3 s late (HLS). Run this again to retry." >&2
    WITH_MEDIAMTX=0
  fi
fi

say "installing systemd user units"
UNITS="${HOME}/.config/systemd/user"
run install -d "$UNITS"
if [[ $DRY -eq 0 ]]; then
  [[ -n "$PYTHON_BIN" ]] || { echo "python3 disappeared" >&2; exit 1; }
  NEW_UNIT="$(sed -e "s|@PYTHON@|$(esc "$PYTHON_BIN")|" -e "s|%h/stream-frame|$(esc "$PREFIX")|g" "$REPO/systemd/streamframe.service")"
  if [[ -f "$UNITS/streamframe.service" && "$(cat "$UNITS/streamframe.service")" != "$NEW_UNIT" ]]; then
    cp "$UNITS/streamframe.service" "$UNITS/streamframe.service.before-update"
    echo "  the service file changes; the one before is $UNITS/streamframe.service.before-update"
  fi
  printf '%s\n' "$NEW_UNIT" > "$UNITS/streamframe.service"
  sed -e "s|%h/stream-frame|$(esc "$PREFIX")|g" \
      "$REPO/systemd/mediamtx.service" > "$UNITS/mediamtx.service"
  # the port is an override, so the unit copy stays readable and re-installs cleanly
  install -d "$UNITS/streamframe.service.d"
  printf '[Service]\nEnvironment=STREAMFRAME_PORT=%s\n' "$PORT" \
      > "$UNITS/streamframe.service.d/10-port.conf"
fi
# user units die with the login session unless lingering is enabled — fatal for a headless box
if [[ $DRY -eq 0 ]]; then
  loginctl enable-linger "$(id -un)" 2>/dev/null \
    || echo "  ! could not enable-linger; run: sudo loginctl enable-linger $(id -un)" >&2
fi
run systemctl --user daemon-reload
run systemctl --user enable streamframe.service
[[ $WITH_MEDIAMTX -eq 1 ]] && run systemctl --user enable mediamtx.service
# an update: whatever is running now still runs the old files. Stopped services stay stopped.
run systemctl --user try-restart streamframe.service
[[ $WITH_MEDIAMTX -eq 1 ]] && run systemctl --user try-restart mediamtx.service

cat <<EOF

Done. Next steps:
  1. restart SteamVR so the compositor picks up the layer:
       systemctl --user restart steamvr.service    (or just relaunch SteamVR)
  2. start the streamer:
       systemctl --user start streamframe.service$([[ $WITH_MEDIAMTX -eq 1 ]] && echo " mediamtx.service")
  3. put the headset on and open:
       http://$(hostname -I 2>/dev/null | awk '{print $1}'):${PORT}/
  4. check health:
       $PREFIX/scripts/smoke-test.sh   (or ./scripts/smoke-test.sh in the repo)
EOF
