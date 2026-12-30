#!/usr/bin/env bash
# Take Stream Frame off this machine again. Recordings stay, and so does everything in the folder that did not
# come from the installer.
#   ./scripts/uninstall.sh               # programs, services, the layer
#   ./scripts/uninstall.sh --settings    # the settings and paired devices as well
#   ./scripts/uninstall.sh --prefix DIR  # when it was installed somewhere else
set -euo pipefail

PREFIX="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SETTINGS=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --prefix) PREFIX="$2"; shift 2 ;;
    --settings) SETTINGS=1; shift ;;
    -h|--help) sed -n '2,7p' "$0"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done
# a checkout or a freshly unpacked archive is not an installation
[[ -f "$PREFIX/server/streamframe.py" && ! -e "$PREFIX/PREBUILT" && ! -e "$PREFIX/.git" ]] || {
  echo "there is no installation in $PREFIX (--prefix says where else to look)" >&2; exit 1; }

UNITS="$HOME/.config/systemd/user"
echo "==> stopping"
systemctl --user disable --now streamframe.service mediamtx.service 2>/dev/null || true
echo "==> removing the services and the Vulkan layer"
rm -f "$UNITS/streamframe.service" "$UNITS/streamframe.service.before-update" "$UNITS/streamframe.service.d/10-port.conf"
# somebody else's MediaMTX may use the same name
if grep -qF "$PREFIX/" "$UNITS/mediamtx.service" 2>/dev/null; then rm -f "$UNITS/mediamtx.service"; fi
rm -f "$UNITS/steamvr.service.d/50-streamframe.conf" "$UNITS/steamvr.service.d/99-streamframe-off.conf"
rmdir "$UNITS/streamframe.service.d" "$UNITS/steamvr.service.d" 2>/dev/null || true
rm -f "$HOME/.local/share/vulkan/implicit_layer.d/streamframe.json"
rm -f "$HOME/.local/share/applications/stream-frame.desktop"
systemctl --user daemon-reload || true

echo "==> removing the programs from $PREFIX"
# by name, never the folder: people keep their own things in it
if [[ -f "$PREFIX/installed-files" ]]; then
  while IFS= read -r name; do
    case "$name" in ""|/*|*..*) continue ;; esac
    rm -f "$PREFIX/$name"
  done < "$PREFIX/installed-files"
  rm -f "$PREFIX/installed-files" "$PREFIX/install.log"
else
  echo "  ! an older version installed them and left no list: run the installer of the new one first, then this again" >&2
fi
rm -rf "$PREFIX"/{server,scripts}/__pycache__
rmdir "$PREFIX"/server/web "$PREFIX"/scripts/ui "$PREFIX"/{bin,layer,config,server,scripts} "$PREFIX" 2>/dev/null || true
if [[ $SETTINGS -eq 1 ]]; then rm -f "$HOME/.config/streamframe/"{settings,paired}.json; rmdir "$HOME/.config/streamframe" 2>/dev/null || true; fi

if [[ -d "$PREFIX" ]]; then echo "  left alone in $PREFIX, not ours: $(ls -A "$PREFIX" | head -5 | tr '\n' ' ')"; fi
echo "Done. SteamVR lets go of the layer when it starts the next time."
