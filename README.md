# TubeFetch — Local HTML YouTube Downloader

A lightweight, zero-dependency HTML web application for downloading YouTube videos and audio locally using `yt-dlp` and `ffmpeg`.

## Why a tiny local server is included

Pure client-side `.html` files cannot download YouTube videos directly in a browser because YouTube enforces CORS restrictions and splits high-resolution video and audio into separate streams that must be muxed with `ffmpeg`.

This project pairs a single self-contained frontend (`index.html`) with a standard-library Python 3 server (`server.py`, no `pip install` needed) that binds only to `127.0.0.1`.

## Requirements

- `python3` (standard library only, no `pip install` needed)
- `yt-dlp` (e.g. `brew install yt-dlp`)
- `ffmpeg` (e.g. `brew install ffmpeg`)

## Quick Start

```bash
git clone https://github.com/typerod/youtube-downloader.git
cd youtube-downloader
./start.sh
```

Or run directly:

```bash
python3 server.py
```

Then open **http://127.0.0.1:8787** in your browser. (If port `8787` is already in use, the server automatically picks the next free port and `./start.sh` opens that exact URL.)

To force a specific custom port:

```bash
YT_WEBAPP_PORT=9000 ./start.sh
```

## Features

- **Video preview**: Paste any YouTube URL to view thumbnail, duration, channel, views, and available resolutions.
- **Format & quality presets**: Best MP4, 4K (2160p), 1440p, 1080p, 720p, 480p, 360p, MP3 audio, and M4A audio.
- **Optional English subtitles**: Embed available English subtitles into MP4 downloads.
- **Real-time progress**: Live download percentage, speed, ETA, and ffmpeg muxing status via Server-Sent Events (SSE), with cancellation support.
- **Built-in library & player**: Play downloaded videos/audio right in the browser (with HTTP range seeking), save them via your browser, or delete them from `./downloads/`.
