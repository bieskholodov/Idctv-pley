# IDC TV Player (Idctv-pley)

**IDC TV Player** is a desktop IPTV player for **Debian 13 (GNOME)**. It provides a GTK 4 interface for watching channels from M3U/M3U8 playlists and discovering and controlling compatible DLNA devices on the local network.

The application is designed for desktop use, with a channel list, grouped playlists, a dedicated video area, and support for normal and fullscreen viewing.

## Features

- **M3U/M3U8 playlists** — load a playlist and browse its channels.
- **Local video library** — folder scanning runs in the background and long lists are rendered in batches to keep the interface responsive; add one or more folders, recursively scan common video formats, search by filename/folder, and play local files in the embedded 16:9 TV-style player, which keeps the video proportional when the window is resized. Poster images such as `poster.jpg`, `folder.jpg`, `cover.jpg`, or a movie-named image are detected automatically. `fanart.jpg`/`backdrop.jpg` is shown behind the idle player, and matching `.nfo`/`.xml` sidecars can supply title, genre, description, and runtime. Generated thumbnails are cached when no poster is found; folder choices and recently played video order are saved between launches.
- **Video playback controls** — pause/resume, seek through files with a timeline and elapsed/total time, and resume local videos from the saved position.
- **Channel groups** — channels are organized by playlist groups; groups can be collapsed and expanded.
- **Search and favorites** — find channels and keep favorites easy to access.
- **Channel logos and names** — display channel logos and emphasize channel names in the list.
- **Playback controls** — play/pause, stop, fullscreen, and previous/next channel.
- **Keyboard navigation** — use the left/right arrow keys to switch channels.
- **Mouse navigation** — supported mouse Back/Forward side buttons can switch to the previous/next channel.
- **Fullscreen video** — watch the video in a separate fullscreen view.
- **DLNA** — discover compatible devices on the local network and use the available playback and volume controls.
- **Volume control** — control local playback volume and, where supported by the device, DLNA TV volume.
- **Russian and English interface** — translations are selected according to the desktop language when available.
- **Debian package** — build and install the application as a `.deb` package.

## Requirements

- Debian 13 or a compatible Debian-based Linux distribution
- GNOME desktop
- Python 3 and GTK 4 / GStreamer runtime dependencies listed in `packaging/debian/control`
- `ffmpeg` for generating video cover thumbnails
- `dpkg-dev` to build the Debian package

## Build a Debian package locally

From the repository root:

```bash
sudo apt-get update
sudo apt-get install -y dpkg-dev
./packaging/build-deb.sh
```

The package is created at:

```text
dist/idctv-pley_0.3.6_all.deb
```

## Install

```bash
sudo apt install ./dist/idctv-pley_0.3.6_all.deb
```

Runtime dependencies are declared in `packaging/debian/control`.

## Automated build

GitHub Actions checks Python syntax and builds the Debian package on pushes, pull requests, and manual workflow runs. The generated `.deb` is uploaded as a workflow artifact.

## Current limitations

- **IPTV archive and catch-up are not implemented.** A playlist attribute such as `catchup="default"` does not by itself provide the archive URL or guarantee that the provider still offers archived programmes.
- **EPG integration is not currently implemented** in the player.
- DLNA capabilities depend on the TV/renderer and the protocols it supports. The app's DLNA controls should not be interpreted as a guarantee that every arbitrary IPTV stream can be sent directly to every TV.

## Project contents

The repository includes the application source, Lua volume helper, assets, Debian packaging files, and GitHub Actions workflow.
