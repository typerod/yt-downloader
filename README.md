# TubeFetch — Local & GitHub Pages HTML YouTube Downloader

A lightweight, zero-dependency HTML web application for previewing and downloading YouTube videos and audio using `yt-dlp` and `ffmpeg`.

**Live Web App (GitHub Pages):** https://typerod.github.io/youtube-downloader/

## How it works

TubeFetch runs seamlessly in two modes:

1. **Full Download Mode (Local or Companion Server):**
   - Run `./start.sh` (or `python3 server.py`) on your machine.
   - Open either **http://127.0.0.1:8787** directly **or** the live GitHub Pages site at **https://typerod.github.io/youtube-downloader/** — the live page automatically connects to your local `server.py` companion (via scoped CORS + Private Network Access headers) for one-click downloads, real-time progress, and in-browser playback.
   - Click the status pill in the top-right to point at a custom port or self-hosted companion URL.
2. **Browser Mode (Zero-Backend Fallback on GitHub Pages):**
   - Even without `server.py` running, anyone visiting the GitHub Pages URL can paste any YouTube link to preview thumbnail/title/channel, pick a format or resolution (`Best MP4`, `4K`–`360p`, `MP3`, `M4A`, optional subtitles), and copy the exact ready-to-run `yt-dlp` CLI command in one click.

## Requirements (for local companion downloads)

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

Then open **http://127.0.0.1:8787** (or **https://typerod.github.io/youtube-downloader/**) in your browser. If port `8787` is already in use, `server.py` automatically picks the next free port and `./start.sh` opens that exact URL.

To force a specific custom port or allow additional CORS origins:

```bash
YT_WEBAPP_PORT=9000 YT_WEBAPP_CORS_ORIGINS="https://your-site.example" ./start.sh
```

## Features

- **Video preview**: Paste any YouTube URL to view thumbnail, duration, channel, views, and available resolutions (with zero-backend oEmbed fallback on GitHub Pages).
- **Format & quality presets**: Best MP4, 4K (2160p), 1440p, 1080p, 720p, 480p, 360p, MP3 audio, and M4A audio.
- **Optional English subtitles**: Embed available English subtitles into MP4 downloads.
- **Real-time progress**: Live download percentage, speed, ETA, and ffmpeg muxing status via Server-Sent Events (SSE), with cancellation support.
- **Built-in library & player**: Play downloaded videos/audio right in the browser (with HTTP range seeking), save them via your browser, or delete them from `./downloads/`.
- **Copyable `yt-dlp` command fallback**: Works directly from GitHub Pages even when no local backend is running.
