# IDC TV Player (Idctv-pley)

**IDC TV Player** is a desktop IPTV and local video player for Debian 13 (GNOME), with M3U/M3U8 playlists and DLNA device discovery.

## Features

- M3U/M3U8 playlists and grouped channels.
- Local video library with background scanning, search, posters and cached thumbnails.
- Embedded GStreamer video playback and playback position resume.
- Search, favorites, channel logos, previous/next channel and keyboard navigation.
- Fullscreen playback and mouse Back/Forward navigation.
- DLNA discovery and supported playback/volume controls.
- Russian and English interface.

## Install and receive automatic updates (Debian 13)

The project provides an APT repository hosted on GitHub Pages. Once configured, normal system updates can install new IDC TV Player versions.

After the APT repository has been published and GitHub Pages enabled, run:

```bash
wget -O /tmp/install-idctv-apt.sh https://raw.githubusercontent.com/bieskholodov/Idctv-pley/main/install-from-apt.sh
sudo sh /tmp/install-idctv-apt.sh
```

To update the app later:

```bash
sudo apt update
sudo apt upgrade
```

The repository currently uses an unsigned APT source marked `trusted=yes` for ease of setup. This avoids a signing-key setup but does not provide package signature verification. Only use it if you trust this project and its GitHub account.

## Manual installation

Download the latest `.deb` from the repository's GitHub Actions build artifact or Releases page, then install it:

```bash
sudo apt install ./idctv-pley_VERSION_all.deb
```

## Build a Debian package locally

```bash
sudo apt-get update
sudo apt-get install -y dpkg-dev
bash ./packaging/build-deb.sh
```

The package is created in `dist/`.

## Automatic repository publishing

GitHub Actions builds the package whenever changes are pushed to `main`, then publishes the package index and `.deb` to the `gh-pages` branch. The repository owner must enable GitHub Pages once in **Settings → Pages**, choosing **Deploy from a branch** and branch **gh-pages**, folder **/(root)**. The APT URL is:

`https://bieskholodov.github.io/Idctv-pley`

## Current limitations

- IPTV archive/catch-up and EPG integration are not currently implemented.
- DLNA functionality depends on the TV/renderer and supported protocols.

## Project contents

Application source, assets, Debian packaging files, and GitHub Actions workflows.
