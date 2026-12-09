# IDC TV Player (Idctv-pley)

GTK 4 IPTV player for Debian with M3U playlist support, GStreamer playback, DLNA renderer discovery/control, and synchronized volume controls.

## Recovered source

This repository was reconstructed after the original GitHub repository was deleted. The application and DLNA volume helper were recovered from the installed Debian package 0.3.2. The original Git history and source-only files could not be restored, so this is a recovery baseline.

## Build a Debian package locally

Requirements: Debian/Ubuntu, Python 3, and `dpkg-deb`.

```bash
sudo apt-get update
sudo apt-get install -y dpkg-dev
./packaging/build-deb.sh
```

The package will be created in `dist/idctv-pley_0.3.2_all.deb`.

## Install

```bash
sudo apt install ./dist/idctv-pley_0.3.2_all.deb
```

Runtime dependencies are declared in `packaging/debian/control`.

## Automated build

GitHub Actions validates Python syntax and builds the Debian package on pushes, pull requests, and manual dispatch. The resulting `.deb` is uploaded as a workflow artifact.

## Notes

The recovered snapshot preserves the application source, Lua volume helper, desktop entry, icon, and the existing compiled translations under `usr/share/locale`. Original tests, editable translation catalogs, and full commit history were not present in the Debian package.
