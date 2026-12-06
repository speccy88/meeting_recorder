#!/usr/bin/env bash
set -euo pipefail

arch="$(uname -m)"
case "$arch" in
    x86_64) deb_arch=amd64 ;;
    aarch64) deb_arch=arm64 ;;
    *) echo "Unsupported package architecture: $arch" >&2; exit 1 ;;
esac
version=0.1.0
prefix="meeting-recorder-$version"
deb_root="build/package-linux/deb-$arch"
app_dir="build/package-linux/MeetingRecorder-$arch.AppDir"
mkdir -p "$deb_root/DEBIAN" "$deb_root/opt/meeting-recorder" "$deb_root/usr/bin" \
         "$deb_root/usr/share/applications" "$deb_root/usr/share/pixmaps" "$app_dir/usr/bin/meeting-recorder"
cp -a dist/meeting-recorder/. "$deb_root/opt/meeting-recorder/"
cp packaging/meeting-recorder.desktop "$deb_root/usr/share/applications/"
cp build/packaging/meeting-recorder.png "$deb_root/usr/share/pixmaps/"
ln -sf /opt/meeting-recorder/meeting-recorder "$deb_root/usr/bin/meeting-recorder"
cat > "$deb_root/DEBIAN/control" <<CONTROL
Package: meeting-recorder
Version: $version
Architecture: $deb_arch
Maintainer: Meeting Recorder contributors
Section: sound
Priority: optional
Depends: ffmpeg, pulseaudio-utils | pipewire-bin, libxcb-cursor0, libxcb-icccm4, libxcb-keysyms1, libegl1, libxkbcommon-x11-0, libspeechd2
Description: Local-first desktop meeting recording and transcription
CONTROL
dpkg-deb --root-owner-group --build "$deb_root" "dist/${prefix}_${deb_arch}.deb"

if command -v appimagetool >/dev/null; then
    cp -a dist/meeting-recorder/. "$app_dir/usr/bin/meeting-recorder/"
    cp packaging/meeting-recorder.desktop "$app_dir/"
    cp build/packaging/meeting-recorder.png "$app_dir/"
    cat > "$app_dir/AppRun" <<'APPRUN'
#!/bin/sh
set -eu
appdir="${APPDIR:-$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)}"
exec "$appdir/usr/bin/meeting-recorder/meeting-recorder" "$@"
APPRUN
    chmod +x "$app_dir/AppRun"
    ARCH="$arch" APPIMAGE_EXTRACT_AND_RUN=1 appimagetool "$app_dir" "dist/$prefix-$arch.AppImage"
fi
