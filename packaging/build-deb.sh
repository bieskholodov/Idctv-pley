#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VERSION="${VERSION:-0.3.25}"
STAGE="$ROOT/build/package"
OUT="$ROOT/dist"
rm -rf "$STAGE"
mkdir -p "$OUT"
# Prevent stale Debian packages from being published alongside the current version.
rm -f "$OUT"/*.deb
mkdir -p "$STAGE/DEBIAN" "$STAGE/usr/bin" "$STAGE/usr/lib/idctv-pley" "$STAGE/usr/share/applications" "$STAGE/usr/share/icons/hicolor/scalable/apps"
install -m 0755 "$ROOT/src/idctv_pley.py" "$STAGE/usr/lib/idctv-pley/idctv_pley.py"
install -m 0644 "$ROOT/src/idctv_volume.lua" "$STAGE/usr/lib/idctv-pley/idctv_volume.lua"
cat > "$STAGE/usr/bin/idctv-pley" <<'LAUNCHER'
#!/bin/sh
exec /usr/bin/python3 /usr/lib/idctv-pley/idctv_pley.py "$@"
LAUNCHER
chmod 0755 "$STAGE/usr/bin/idctv-pley"
install -m 0644 "$ROOT/assets/com.bieskholodov.IdctvPley.desktop" "$STAGE/usr/share/applications/com.bieskholodov.IdctvPley.desktop"
install -m 0644 "$ROOT/assets/com.bieskholodov.IdctvPley.svg" "$STAGE/usr/share/icons/hicolor/scalable/apps/com.bieskholodov.IdctvPley.svg"
install -m 0644 "$ROOT/packaging/debian/control" "$STAGE/DEBIAN/control"
# Keep the Debian control metadata in sync with the package filename/version.
sed -i "s/^Version:.*/Version: $VERSION/" "$STAGE/DEBIAN/control"
if [ -d "$ROOT/usr/share/locale" ]; then
  mkdir -p "$STAGE/usr/share/locale"
  cp -a "$ROOT/usr/share/locale/." "$STAGE/usr/share/locale/"
fi
dpkg-deb --root-owner-group --build "$STAGE" "$OUT/idctv-pley_${VERSION}_all.deb"
dpkg-deb --info "$OUT/idctv-pley_${VERSION}_all.deb"
echo "Built: $OUT/idctv-pley_${VERSION}_all.deb"
