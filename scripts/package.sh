#!/usr/bin/env bash
# Build the archive people download: everything install.sh needs, layer and encoder already compiled.
#   ./scripts/package.sh            # -> dist/stream-frame-<version>-linux-<arch>.tar.gz and its .sha256
# Run it on the oldest Linux you want to support: the binaries need at least the C library they were built with.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

VERSION="$(sed -n 's/^VERSION = "\([^"]*\)".*/\1/p' server/streamframe.py)"
[[ -n "$VERSION" ]] || { echo "no VERSION in server/streamframe.py" >&2; exit 1; }
case "$(uname -s)-$(uname -m)" in
  Linux-aarch64) ARCH=arm64 ;;
  Linux-x86_64)  ARCH=amd64 ;;
  *) echo "package on Linux, arm64 or x86_64 (this is $(uname -s) $(uname -m))" >&2; exit 1 ;;
esac

rm -rf build/libvrcap.so build/sfenc build/sfpose build/sfcode
make layer sfenc sfpose sfcode
NAME="stream-frame-$VERSION-linux-$ARCH"
OUT="dist/$NAME"
rm -rf "$OUT" "$OUT.tar.gz" "$OUT.tar.gz.sha256"
mkdir -p "$OUT/build" "$OUT/layer" "$OUT/scripts" "$OUT/server/web"
install -m 755 build/libvrcap.so build/sfenc build/sfpose build/sfcode "$OUT/build/"
install -m 644 layer/vrcap_layer.json "$OUT/layer/"
install -m 755 scripts/{install,capture-off,smoke-test,hotspot-share,deck-player,deck-stream,uninstall}.sh scripts/app.py "$OUT/scripts/"
install -m 644 scripts/{qrpng,window}.py "$OUT/scripts/"
install -D -m 644 scripts/ui/Main.qml "$OUT/scripts/ui/Main.qml"
install -m 644 server/*.py "$OUT/server/"
install -m 644 server/web/* "$OUT/server/web/"
cp -R config systemd docs README.md CHANGELOG.md SECURITY.md LICENSE "$OUT/"
rm -rf "$OUT/docs/img"
# install.sh looks for this file: with it nothing gets compiled, and a wrong machine is refused by name
printf 'version=%s\narch=%s\ncommit=%s\n' "$VERSION" "$(uname -m)" "${GITHUB_SHA:-$(git rev-parse HEAD 2>/dev/null || echo unknown)}" > "$OUT/PREBUILT"
tar -C dist --owner=0 --group=0 --sort=name -czf "$OUT.tar.gz" "$NAME"
(cd dist && sha256sum "$NAME.tar.gz" > "$NAME.tar.gz.sha256")
rm -rf "$OUT"
echo "built $OUT.tar.gz ($(du -h "$OUT.tar.gz" | cut -f1))"
