#!/usr/bin/env bash
# The two files for a double click, once both packages are there:
#   ./scripts/make-setup.sh dist     # -> dist/stream-frame-setup.sh, dist/stream-frame-install.desktop
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DIST="${1:?where are the packages?}"
VERSION="$(sed -n 's/^VERSION = "\([^"]*\)".*/\1/p' "$HERE/../server/streamframe.py")"
sum() { sha256sum "$DIST/stream-frame-$VERSION-linux-$1.tar.gz" | cut -d' ' -f1; }
ARM="$(sum arm64)"; AMD="$(sum amd64)"
[[ ${#ARM} -eq 64 && ${#AMD} -eq 64 ]] || { echo "both packages have to be in $DIST" >&2; exit 1; }
sed -e "s/@VERSION@/$VERSION/g" -e "s/@SHA_ARM64@/$ARM/" -e "s/@SHA_AMD64@/$AMD/" "$HERE/setup.sh.in" > "$DIST/stream-frame-setup.sh"
install -m 755 "$HERE/stream-frame-install.desktop" "$DIST/"
bash -n "$DIST/stream-frame-setup.sh"
echo "made $DIST/stream-frame-setup.sh and stream-frame-install.desktop for $VERSION"
