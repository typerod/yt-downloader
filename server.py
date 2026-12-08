#!/usr/bin/env python3
"""
Local zero-dependency HTTP server for the yt-downloader HTML webapp.
Serves index.html and bridges requests to locally installed yt-dlp and ffmpeg.
"""

from __future__ import annotations

import argparse
import errno
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
import webbrowser
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional

APP_VERSION = "1.3.0"

BASE_DIR = Path(__file__).resolve().parent
INDEX_HTML = BASE_DIR / "index.html"
CONFIG_FILE = BASE_DIR / ".yt-downloader-config.json"
DEFAULT_DOWNLOADS_DIR = BASE_DIR / "downloads"
DEFAULT_DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
DOWNLOADS_DIR = DEFAULT_DOWNLOADS_DIR

MAX_CONCURRENT_DOWNLOADS = 2
MAX_BATCH_URLS = 50

CLIP_TIMESTAMP_RE = re.compile(r"^\d+(?::\d{1,2}){0,2}(?:\.\d{1,2})?$")

CONFIG_LOCK = threading.Lock()
DOWNLOAD_SEMAPHORE = threading.Semaphore(MAX_CONCURRENT_DOWNLOADS)

ALLOWED_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtu.be",
    "www.youtu.be",
    "youtube-nocookie.com",
    "www.youtube-nocookie.com",
}

VALID_FORMATS = {
    "best_mp4",
    "2160",
    "1440",
    "1080",
    "720",
    "480",
    "360",
    "audio_mp3",
    "audio_m4a",
}

IGNORED_EXTENSIONS = {".part", ".ytdl", ".tmp", ".temp", ".aria2"}

DEFAULT_CORS_ORIGINS = {
    "https://typerod.github.io",
}


def is_allowed_cors_origin(origin: str) -> bool:
    """Allow GitHub Pages, local loopback origins, and optional YT_WEBAPP_CORS_ORIGINS."""
    if not origin:
        return False
    origin = origin.strip().rstrip("/")
    if origin in DEFAULT_CORS_ORIGINS:
        return True
    extra = os.environ.get("YT_WEBAPP_CORS_ORIGINS", "")
    for item in extra.split(","):
        cleaned = item.strip().rstrip("/")
        if cleaned and (cleaned == "*" or cleaned == origin):
            return True
    parsed = urllib.parse.urlparse(origin)
    if parsed.scheme in ("http", "https") and parsed.hostname in ("127.0.0.1", "localhost"):
        return True
    return False


def build_env() -> Dict[str, str]:
    """Ensure Homebrew and common local bin directories are on PATH."""
    env = os.environ.copy()
    extra_paths = ["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"]
    current = env.get("PATH", "")
    parts = [p for p in current.split(os.pathsep) if p]
    for p in extra_paths:
        if p not in parts and os.path.isdir(p):
            parts.insert(0, p)
    env["PATH"] = os.pathsep.join(parts)
    return env


def find_binary(name: str) -> Optional[str]:
    env = build_env()
    return shutil.which(name, path=env["PATH"])


def _is_within_home(path: Path) -> bool:
    home = Path.home().resolve()
    resolved = path.resolve()
    try:
        resolved.relative_to(home)
        return True
    except ValueError:
        return False


def get_downloads_dir() -> Path:
    """Return active downloads directory from config, falling back to DEFAULT_DOWNLOADS_DIR."""
    with CONFIG_LOCK:
        if CONFIG_FILE.is_file():
            try:
                raw_cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
                if isinstance(raw_cfg, dict):
                    raw_dir = raw_cfg.get("downloads_dir", "")
                    if isinstance(raw_dir, str) and raw_dir.strip():
                        candidate = Path(raw_dir.strip()).expanduser().resolve()
                        if _is_within_home(candidate):
                            if not candidate.exists():
                                candidate.mkdir(parents=True, exist_ok=True)
                            if candidate.is_dir() and os.access(candidate, os.W_OK):
                                return candidate
            except Exception:
                pass
    DEFAULT_DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
    return DEFAULT_DOWNLOADS_DIR.resolve()


def set_downloads_dir(raw_path: str) -> Dict[str, Any]:
    """Validate and persist a custom download folder (or empty string to reset to default)."""
    if raw_path is None:
        raw_path = ""
    if not isinstance(raw_path, str):
        raise ValueError("downloads_dir must be a string.")
    cleaned = raw_path.strip()
    default_resolved = DEFAULT_DOWNLOADS_DIR.resolve()

    if not cleaned:
        with CONFIG_LOCK:
            if CONFIG_FILE.exists():
                CONFIG_FILE.unlink()
        default_resolved.mkdir(parents=True, exist_ok=True)
        return {
            "ok": True,
            "downloads_dir": str(default_resolved),
            "default_downloads_dir": str(default_resolved),
            "is_custom": False,
        }

    candidate = Path(cleaned).expanduser().resolve()
    home = Path.home().resolve()
    if not _is_within_home(candidate):
        raise ValueError(f"Download folder must be inside your home directory ({home}).")
    if candidate.exists() and not candidate.is_dir():
        raise ValueError("Selected path is a file, not a directory.")

    try:
        candidate.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ValueError(f"Cannot create folder: {exc}")

    if not os.access(candidate, os.W_OK):
        raise ValueError("Selected folder is not writable.")

    with CONFIG_LOCK:
        if candidate == default_resolved:
            if CONFIG_FILE.exists():
                CONFIG_FILE.unlink()
        else:
            CONFIG_FILE.write_text(
                json.dumps({"downloads_dir": str(candidate)}, indent=2) + "\n",
                encoding="utf-8",
            )

    active = get_downloads_dir()
    return {
        "ok": True,
        "downloads_dir": str(active),
        "default_downloads_dir": str(default_resolved),
        "is_custom": active.resolve() != default_resolved,
    }


def validate_youtube_url(url: str) -> str:
    if url is None:
        url = ""
    if not isinstance(url, str):
        raise ValueError("Please enter a valid YT URL.")
    url = url.strip()
    if not url:
        raise ValueError("Please enter a YT URL.")
    if any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise ValueError("URL must not contain whitespace or control characters.")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("URL must start with http:// or https://.")
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_HOSTS:
        raise ValueError("Only YT URLs (youtube.com or youtu.be) are supported.")
    return url


def is_playlist_url(url: str) -> bool:
    """Return True if URL points to a YouTube playlist or includes a list= query param."""
    parsed = urllib.parse.urlparse(url)
    qs = urllib.parse.parse_qs(parsed.query)
    if qs.get("list") and any(v.strip() for v in qs["list"]):
        return True
    path = (parsed.path or "").rstrip("/").lower()
    if path == "/playlist" or path.endswith("/playlist"):
        return True
    return False


def parse_timestamp_seconds(raw: str) -> Optional[float]:
    """Parse empty, SS, MM:SS, HH:MM:SS (with optional .dd decimals) into seconds."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError("Timestamp must be a string.")
    cleaned = raw.strip()
    if not cleaned:
        return None
    if not CLIP_TIMESTAMP_RE.match(cleaned):
        raise ValueError(
            f"Invalid timestamp '{cleaned}'. Use SS, MM:SS, or HH:MM:SS (e.g. 0:30 or 1:23.5)."
        )
    parts = cleaned.split(":")
    if len(parts) == 1:
        return float(parts[0])
    if len(parts) == 2:
        minutes = int(parts[0])
        seconds = float(parts[1])
        if seconds >= 60.0:
            raise ValueError(f"Invalid timestamp '{cleaned}': seconds must be < 60.")
        return minutes * 60.0 + seconds
    hours = int(parts[0])
    minutes = int(parts[1])
    seconds = float(parts[2])
    if minutes >= 60 or seconds >= 60.0:
        raise ValueError(f"Invalid timestamp '{cleaned}': minutes and seconds must be < 60.")
    return hours * 3600.0 + minutes * 60.0 + seconds


def validate_clip_range(start: str, end: str) -> tuple[str, str]:
    """Validate optional clip start/end timestamps and ensure end > start when both given."""
    start_clean = (start or "").strip() if isinstance(start, str) else ("" if start is None else None)
    end_clean = (end or "").strip() if isinstance(end, str) else ("" if end is None else None)
    if start_clean is None:
        raise ValueError("clip_start must be a string.")
    if end_clean is None:
        raise ValueError("clip_end must be a string.")

    start_sec = parse_timestamp_seconds(start_clean)
    end_sec = parse_timestamp_seconds(end_clean)
    if start_sec is not None and end_sec is not None:
        if end_sec <= start_sec:
            raise ValueError("Clip end time must be greater than start time.")
    elif start_sec is None and end_sec is not None and end_sec <= 0.0:
        raise ValueError("Clip end time must be greater than 0.")
    return start_clean, end_clean


def format_duration(seconds: Any) -> str:
    """Format numeric seconds into M:SS or H:MM:SS."""
    if not isinstance(seconds, (int, float)) or seconds <= 0:
        return ""
    total = int(seconds)
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def safe_download_path(filename: str) -> Optional[Path]:
    """Resolve filename strictly inside active downloads dir to prevent path traversal."""
    if not filename or "/" in filename or "\\" in filename or filename in (".", ".."):
        return None
    downloads_dir = get_downloads_dir().resolve()
    candidate = (downloads_dir / filename).resolve()
    try:
        candidate.relative_to(downloads_dir)
    except ValueError:
        return None
    if not candidate.is_file():
        return None
    return candidate


@dataclass
class DownloadJob:
    job_id: str
    url: str
    fmt: str
    title: str = ""
    status: str = "starting"  # queued | starting | downloading | processing | done | error | cancelled
    percent: float = 0.0
    speed: str = ""
    eta: str = ""
    downloaded: str = ""
    total: str = ""
    message: str = "Initializing download..."
    filename: str = ""
    error: str = ""
    clip_start: str = ""
    clip_end: str = ""
    created_at: float = field(default_factory=time.time)
    proc: Optional[subprocess.Popen] = None
    cancelled: bool = False
    version: int = 0
    cond: threading.Condition = field(default_factory=threading.Condition)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "job_id": self.job_id,
            "url": self.url,
            "format": self.fmt,
            "title": self.title,
            "status": self.status,
            "percent": round(self.percent, 1),
            "speed": self.speed,
            "eta": self.eta,
            "downloaded": self.downloaded,
            "total": self.total,
            "message": self.message,
            "filename": self.filename,
            "error": self.error,
            "clip_start": self.clip_start,
            "clip_end": self.clip_end,
        }

    def update(self, **kwargs: Any) -> None:
        with self.cond:
            for k, v in kwargs.items():
                setattr(self, k, v)
            self.version += 1
            self.cond.notify_all()


JOBS: Dict[str, DownloadJob] = {}
JOBS_LOCK = threading.Lock()


def parse_percent(raw: str) -> Optional[float]:
    m = re.search(r"(\d+(?:\.\d+)?)", raw or "")
    if not m:
        return None
    val = float(m.group(1))
    return max(0.0, min(100.0, val))


def build_ytdlp_command(
    yt_dlp_bin: str,
    ffmpeg_bin: Optional[str],
    url: str,
    fmt: str,
    embed_subs: bool = False,
    clip_start: str = "",
    clip_end: str = "",
) -> List[str]:
    c_start, c_end = validate_clip_range(clip_start, clip_end)
    output_template = str(get_downloads_dir() / "%(title).120B [%(id)s].%(ext)s")
    cmd = [
        yt_dlp_bin,
        "--newline",
        "--no-playlist",
        "--no-warnings",
        "--no-simulate",
        "--windows-filenames",
        "--add-metadata",
        "--progress-template",
        (
            "download:PROGRESS|%(progress._percent_str)s|%(progress._speed_str)s|"
            "%(progress._eta_str)s|%(progress._downloaded_bytes_str)s|"
            "%(progress._total_bytes_str)s"
        ),
        "--print",
        "after_move:FINAL_FILE:%(filepath)s",
        "-o",
        output_template,
    ]

    if ffmpeg_bin:
        cmd.extend(["--ffmpeg-location", str(Path(ffmpeg_bin).parent)])

    if fmt == "audio_mp3":
        cmd.extend(["-x", "--audio-format", "mp3", "--audio-quality", "0"])
    elif fmt == "audio_m4a":
        cmd.extend(["-x", "--audio-format", "m4a", "--audio-quality", "0"])
    elif fmt == "best_mp4":
        cmd.extend([
            "-f",
            "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best",
            "--merge-output-format",
            "mp4",
        ])
    elif fmt in ("2160", "1440", "1080", "720", "480", "360"):
        h = fmt
        cmd.extend([
            "-f",
            (
                f"bestvideo[height<={h}][ext=mp4]+bestaudio[ext=m4a]/"
                f"bestvideo[height<={h}]+bestaudio/best[height<={h}]/best"
            ),
            "--merge-output-format",
            "mp4",
        ])

    if embed_subs and fmt not in ("audio_mp3", "audio_m4a"):
        cmd.extend(["--write-subs", "--write-auto-subs", "--sub-langs", "en.*", "--embed-subs"])

    if c_start or c_end:
        section_start = c_start or "0"
        section_end = c_end or "inf"
        cmd.extend(["--download-sections", f"*{section_start}-{section_end}", "--force-keyframes-at-cuts"])

    cmd.extend(["--", url])
    return cmd


def _execute_download_job(job: DownloadJob, embed_subs: bool = False) -> None:
    yt_dlp_bin = find_binary("yt-dlp")
    ffmpeg_bin = find_binary("ffmpeg")
    if not yt_dlp_bin:
        job.update(
            status="error",
            error="yt-dlp is not installed or not found on PATH.",
            message="Missing yt-dlp",
        )
        return

    try:
        cmd = build_ytdlp_command(
            yt_dlp_bin,
            ffmpeg_bin,
            job.url,
            job.fmt,
            embed_subs=embed_subs,
            clip_start=job.clip_start,
            clip_end=job.clip_end,
        )
    except ValueError as exc:
        job.update(status="error", error=str(exc), message="Invalid download parameters")
        return

    env = build_env()

    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            env=env,
        )
        job.update(proc=proc, status="downloading", message="Connecting to video source...")
        if job.cancelled and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass
    except Exception as exc:
        job.update(status="error", error=str(exc), message="Failed to start yt-dlp")
        return

    final_filepath = ""
    last_error_lines: List[str] = []

    assert proc.stdout is not None
    try:
        for raw_line in proc.stdout:
            line = raw_line.strip()
            if not line:
                continue

            if line.startswith("PROGRESS|"):
                parts = [p.strip() for p in line.split("|")]
                if len(parts) >= 6:
                    pct = parse_percent(parts[1])
                    speed = "" if parts[2] in ("NA", "Unknown", "N/A") else parts[2]
                    eta = "" if parts[3] in ("NA", "Unknown", "N/A") else parts[3]
                    dl = "" if parts[4] in ("NA", "Unknown", "N/A") else parts[4]
                    tot = "" if parts[5] in ("NA", "Unknown", "N/A") else parts[5]
                    updates: Dict[str, Any] = {
                        "status": "downloading",
                        "speed": speed,
                        "eta": eta,
                        "downloaded": dl,
                        "total": tot,
                        "message": "Downloading media streams...",
                    }
                    if pct is not None:
                        updates["percent"] = pct
                    job.update(**updates)
                continue

            if line.startswith("FINAL_FILE:"):
                final_filepath = line[len("FINAL_FILE:") :].strip()
                continue

            if (
                line.startswith("[Merger]")
                or line.startswith("[ExtractAudio]")
                or line.startswith("[EmbedSubtitle]")
                or line.startswith("[Metadata]")
                or line.startswith("[ffmpeg]")
            ):
                job.update(
                    status="processing",
                    percent=99.0,
                    speed="",
                    eta="",
                    message="Processing & muxing with ffmpeg...",
                )
                continue

            if line.startswith("ERROR:"):
                last_error_lines.append(line[len("ERROR:") :].strip())
            elif "ERROR" in line:
                last_error_lines.append(line)

        return_code = proc.wait()
    except Exception as exc:
        job.update(status="error", error=str(exc), message="Download interrupted")
        return

    if job.cancelled:
        job.update(status="cancelled", message="Download cancelled")
        return

    if return_code != 0:
        err_msg = last_error_lines[-1] if last_error_lines else f"yt-dlp exited with code {return_code}"
        job.update(status="error", error=err_msg, message="Download failed")
        return

    filename = ""
    if final_filepath:
        p = Path(final_filepath)
        if p.exists():
            filename = p.name

    job.update(
        status="done",
        percent=100.0,
        speed="",
        eta="",
        filename=filename,
        message="Download complete!",
    )


def run_download_job(job: DownloadJob, embed_subs: bool = False) -> None:
    """Acquire a bounded concurrency slot, skip if cancelled while queued, and execute."""
    acquired = False
    while not acquired:
        if job.cancelled:
            job.update(status="cancelled", message="Download cancelled")
            return
        acquired = DOWNLOAD_SEMAPHORE.acquire(timeout=0.1)

    try:
        if job.cancelled:
            job.update(status="cancelled", message="Download cancelled")
            return
        job.update(status="starting", message="Initializing download...")
        _execute_download_job(job, embed_subs=embed_subs)
    finally:
        DOWNLOAD_SEMAPHORE.release()


def _format_single_video_info(data: Dict[str, Any], url: str) -> Dict[str, Any]:
    heights = set()
    for f in data.get("formats") or []:
        h = f.get("height")
        vcodec = f.get("vcodec")
        if isinstance(h, int) and h >= 240 and vcodec and vcodec != "none":
            heights.add(h)

    standard_heights = [2160, 1440, 1080, 720, 480, 360]
    available_heights = [h for h in standard_heights if any(avail >= h for avail in heights)]
    if not available_heights:
        available_heights = [1080, 720, 480, 360]

    duration = data.get("duration") or 0
    return {
        "is_playlist": False,
        "has_playlist": is_playlist_url(url),
        "id": data.get("id", ""),
        "title": data.get("title", "Untitled Video"),
        "uploader": data.get("uploader") or data.get("channel") or "Unknown Channel",
        "duration": duration,
        "duration_string": data.get("duration_string") or format_duration(duration),
        "view_count": data.get("view_count") or 0,
        "upload_date": data.get("upload_date") or "",
        "thumbnail": data.get("thumbnail") or "",
        "webpage_url": data.get("webpage_url") or url,
        "available_heights": available_heights,
    }


def fetch_playlist_info(url: str) -> Dict[str, Any]:
    yt_dlp_bin = find_binary("yt-dlp")
    if not yt_dlp_bin:
        raise RuntimeError("yt-dlp is not installed or not found on PATH.")

    cmd = [
        yt_dlp_bin,
        "--flat-playlist",
        "--dump-single-json",
        "--no-warnings",
        "--playlist-end",
        str(MAX_BATCH_URLS),
        "--",
        url,
    ]
    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=45,
        env=build_env(),
    )
    if res.returncode != 0:
        err = (res.stderr or res.stdout or "Failed to fetch playlist info").strip()
        err_lines = [l for l in err.splitlines() if l.strip()]
        raise RuntimeError(err_lines[-1] if err_lines else "Could not fetch playlist info.")

    data = json.loads(res.stdout)
    if data.get("_type") != "playlist" and "entries" not in data:
        return _format_single_video_info(data, url)

    playlist_uploader = data.get("uploader") or data.get("channel") or "Unknown Channel"
    entries: List[Dict[str, Any]] = []
    for raw_entry in (data.get("entries") or [])[:MAX_BATCH_URLS]:
        if not isinstance(raw_entry, dict):
            continue
        entry_id = str(raw_entry.get("id") or "").strip()
        raw_url = str(raw_entry.get("webpage_url") or raw_entry.get("url") or "").strip()
        if raw_url.startswith(("http://", "https://")):
            entry_url = raw_url
        elif entry_id:
            entry_url = f"https://www.youtube.com/watch?v={entry_id}"
        elif raw_url:
            entry_url = f"https://www.youtube.com/watch?v={raw_url}"
        else:
            continue

        thumb = raw_entry.get("thumbnail") or ""
        if not thumb:
            thumbs = raw_entry.get("thumbnails") or []
            if isinstance(thumbs, list):
                for t in reversed(thumbs):
                    if isinstance(t, dict) and t.get("url"):
                        thumb = str(t["url"])
                        break
        if not thumb and entry_id:
            thumb = f"https://i.ytimg.com/vi/{entry_id}/hqdefault.jpg"

        duration = raw_entry.get("duration") or 0
        duration_string = raw_entry.get("duration_string") or format_duration(duration)
        entries.append(
            {
                "id": entry_id,
                "title": raw_entry.get("title") or "Untitled Video",
                "url": entry_url,
                "duration": duration,
                "duration_string": duration_string,
                "uploader": raw_entry.get("uploader") or raw_entry.get("channel") or playlist_uploader,
                "thumbnail": thumb,
            }
        )

    return {
        "is_playlist": True,
        "id": data.get("id") or "",
        "title": data.get("title") or "Untitled Playlist",
        "uploader": playlist_uploader,
        "count": len(entries),
        "entries": entries,
    }


def fetch_video_info(url: str, allow_playlist: bool = False) -> Dict[str, Any]:
    if allow_playlist and is_playlist_url(url):
        return fetch_playlist_info(url)

    yt_dlp_bin = find_binary("yt-dlp")
    if not yt_dlp_bin:
        raise RuntimeError("yt-dlp is not installed or not found on PATH.")

    cmd = [
        yt_dlp_bin,
        "--dump-single-json",
        "--no-playlist",
        "--no-warnings",
        "--skip-download",
        "--",
        url,
    ]
    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=35,
        env=build_env(),
    )
    if res.returncode != 0:
        err = (res.stderr or res.stdout or "Failed to fetch video info").strip()
        err_lines = [l for l in err.splitlines() if l.strip()]
        raise RuntimeError(err_lines[-1] if err_lines else "Could not fetch video info.")

    data = json.loads(res.stdout)
    return _format_single_video_info(data, url)


def list_downloaded_files() -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    downloads_dir = get_downloads_dir()
    if not downloads_dir.exists():
        return items
    for entry in downloads_dir.iterdir():
        if not entry.is_file():
            continue
        if entry.name.startswith("."):
            continue
        if entry.suffix.lower() in IGNORED_EXTENSIONS:
            continue
        stat = entry.stat()
        items.append(
            {
                "name": entry.name,
                "size": stat.st_size,
                "modified": stat.st_mtime,
                "ext": entry.suffix.lstrip(".").lower(),
            }
        )
    items.sort(key=lambda x: x["modified"], reverse=True)
    return items


STATIC_ASSETS: Dict[str, str] = {
    "/icon.svg": "image/svg+xml",
    "/favicon.ico": "image/x-icon",
    "/apple-touch-icon.png": "image/png",
    "/icon-192.png": "image/png",
    "/icon-512.png": "image/png",
    "/manifest.webmanifest": "application/manifest+json; charset=utf-8",
}


class AppHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        sys.stderr.write(f"[yt-webapp] {self.address_string()} - {format % args}\n")

    def _send_cors_headers(self) -> None:
        origin = self.headers.get("Origin") or ""
        if is_allowed_cors_origin(origin):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            if (self.headers.get("Access-Control-Request-Private-Network") or "").lower() == "true":
                self.send_header("Access-Control-Allow-Private-Network", "true")

    def do_OPTIONS(self) -> None:
        self.send_response(HTTPStatus.NO_CONTENT)
        self._send_cors_headers()
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _send_json(self, payload: Any, status: int = HTTPStatus.OK) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self._send_cors_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0:
            return {}
        if length > 1024 * 256:
            raise ValueError("Request body is too large.")
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object.")
        return data

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            if not INDEX_HTML.exists():
                self._send_json({"error": "index.html not found"}, HTTPStatus.NOT_FOUND)
                return
            data = INDEX_HTML.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(data)
            return

        if path in STATIC_ASSETS:
            asset_path = BASE_DIR / path.lstrip("/")
            if not asset_path.is_file():
                self._send_json({"error": "Asset not found"}, HTTPStatus.NOT_FOUND)
                return
            data = asset_path.read_bytes()
            self.send_response(HTTPStatus.OK)
            self._send_cors_headers()
            self.send_header("Content-Type", STATIC_ASSETS[path])
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/api/health":
            self._send_json(
                {
                    "ok": True,
                    "version": APP_VERSION,
                    "yt_dlp": bool(find_binary("yt-dlp")),
                    "ffmpeg": bool(find_binary("ffmpeg")),
                    "downloads_dir": str(get_downloads_dir()),
                }
            )
            return

        if path == "/api/config":
            active = get_downloads_dir()
            default_resolved = DEFAULT_DOWNLOADS_DIR.resolve()
            self._send_json(
                {
                    "downloads_dir": str(active),
                    "default_downloads_dir": str(default_resolved),
                    "is_custom": active.resolve() != default_resolved,
                }
            )
            return

        if path == "/api/files":
            self._send_json({"files": list_downloaded_files()})
            return

        if path.startswith("/api/progress/"):
            job_id = path[len("/api/progress/") :]
            with JOBS_LOCK:
                job = JOBS.get(job_id)
            if not job:
                self._send_json({"error": "Job not found"}, HTTPStatus.NOT_FOUND)
                return
            self._stream_progress(job)
            return

        if path.startswith("/api/file/"):
            raw_name = path[len("/api/file/") :]
            filename = urllib.parse.unquote(raw_name)
            file_path = safe_download_path(filename)
            if not file_path:
                self._send_json({"error": "File not found"}, HTTPStatus.NOT_FOUND)
                return
            inline = query.get("inline", ["0"])[0] == "1"
            self._serve_file(file_path, inline=inline)
            return

        self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/api/info":
            try:
                body = self._read_json_body()
                url = validate_youtube_url(body.get("url", ""))
                allow_playlist = bool(body.get("allow_playlist", False))
                info = fetch_video_info(url, allow_playlist=allow_playlist)
                self._send_json(info)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            except subprocess.TimeoutExpired:
                self._send_json(
                    {"error": "Timed out while fetching video metadata."},
                    HTTPStatus.GATEWAY_TIMEOUT,
                )
            except Exception as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        if path == "/api/config":
            try:
                body = self._read_json_body()
                if "downloads_dir" not in body:
                    raise ValueError("Missing 'downloads_dir' field.")
                raw_dir = body.get("downloads_dir")
                if raw_dir is None:
                    raw_dir = ""
                if not isinstance(raw_dir, str):
                    raise ValueError("'downloads_dir' must be a string.")
                result = set_downloads_dir(raw_dir)
                self._send_json(result)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            except Exception:
                self._send_json({"error": "Invalid JSON body"}, HTTPStatus.BAD_REQUEST)
            return

        if path == "/api/download":
            try:
                body = self._read_json_body()
                url = validate_youtube_url(body.get("url", ""))
                fmt = str(body.get("format") or "best_mp4")
                if fmt not in VALID_FORMATS:
                    raise ValueError(f"Unsupported format: {fmt}")
                embed_subs = bool(body.get("subtitles", False))
                title = str(body.get("title") or "")[:200]
                clip_start, clip_end = validate_clip_range(
                    body.get("clip_start", ""),
                    body.get("clip_end", ""),
                )
            except ValueError as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            except Exception:
                self._send_json({"error": "Invalid JSON body"}, HTTPStatus.BAD_REQUEST)
                return

            job_id = uuid.uuid4().hex[:12]
            job = DownloadJob(
                job_id=job_id,
                url=url,
                fmt=fmt,
                title=title,
                status="queued",
                message="Queued...",
                clip_start=clip_start,
                clip_end=clip_end,
            )
            with JOBS_LOCK:
                JOBS[job_id] = job
            snapshot = job.to_dict()

            t = threading.Thread(target=run_download_job, args=(job, embed_subs), daemon=True)
            t.start()

            self._send_json(snapshot, HTTPStatus.ACCEPTED)
            return

        if path == "/api/download-batch":
            try:
                body = self._read_json_body()
                fmt = str(body.get("format") or "best_mp4")
                if fmt not in VALID_FORMATS:
                    raise ValueError(f"Unsupported format: {fmt}")
                embed_subs = bool(body.get("subtitles", False))
                clip_start, clip_end = validate_clip_range(
                    body.get("clip_start", ""),
                    body.get("clip_end", ""),
                )

                raw_items = body.get("items")
                raw_urls = body.get("urls")
                validated_entries: List[tuple[str, str]] = []

                if raw_items is not None:
                    if not isinstance(raw_items, list):
                        raise ValueError("'items' must be a list.")
                    for item in raw_items:
                        if isinstance(item, dict):
                            u = validate_youtube_url(item.get("url", ""))
                            t_title = str(item.get("title") or "")[:200]
                            validated_entries.append((u, t_title))
                        elif isinstance(item, str):
                            u = validate_youtube_url(item)
                            validated_entries.append((u, ""))
                        else:
                            raise ValueError("Each item must be an object with a 'url' field.")

                if raw_urls is not None:
                    if not isinstance(raw_urls, list):
                        raise ValueError("'urls' must be a list.")
                    for raw_u in raw_urls:
                        if not isinstance(raw_u, str):
                            raise ValueError("Each URL in 'urls' must be a string.")
                        if not raw_u.strip():
                            continue
                        u = validate_youtube_url(raw_u)
                        validated_entries.append((u, ""))

                if not validated_entries:
                    raise ValueError("Please provide at least one YT URL.")
                if len(validated_entries) > MAX_BATCH_URLS:
                    raise ValueError(f"Batch limit is {MAX_BATCH_URLS} URLs per request.")
            except ValueError as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            except Exception:
                self._send_json({"error": "Invalid JSON body"}, HTTPStatus.BAD_REQUEST)
                return

            jobs: List[DownloadJob] = []
            snapshots: List[Dict[str, Any]] = []
            for item_url, item_title in validated_entries:
                job_id = uuid.uuid4().hex[:12]
                job = DownloadJob(
                    job_id=job_id,
                    url=item_url,
                    fmt=fmt,
                    title=item_title,
                    status="queued",
                    message="Queued...",
                    clip_start=clip_start,
                    clip_end=clip_end,
                )
                with JOBS_LOCK:
                    JOBS[job_id] = job
                jobs.append(job)
                snapshots.append(job.to_dict())

            for job in jobs:
                t = threading.Thread(target=run_download_job, args=(job, embed_subs), daemon=True)
                t.start()

            self._send_json({"jobs": snapshots}, HTTPStatus.ACCEPTED)
            return

        if path.startswith("/api/cancel/"):
            job_id = path[len("/api/cancel/") :]
            with JOBS_LOCK:
                job = JOBS.get(job_id)
            if not job:
                self._send_json({"error": "Job not found"}, HTTPStatus.NOT_FOUND)
                return
            job.cancelled = True
            proc = job.proc
            if proc and proc.poll() is None:
                try:
                    proc.terminate()
                except Exception:
                    pass
            job.update(status="cancelled", message="Download cancelled")
            self._send_json({"ok": True})
            return

        self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)

    def do_DELETE(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path.startswith("/api/file/"):
            raw_name = path[len("/api/file/") :]
            filename = urllib.parse.unquote(raw_name)
            file_path = safe_download_path(filename)
            if not file_path:
                self._send_json({"error": "File not found"}, HTTPStatus.NOT_FOUND)
                return
            try:
                file_path.unlink()
                self._send_json({"ok": True})
            except Exception as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)

    def _stream_progress(self, job: DownloadJob) -> None:
        self.send_response(HTTPStatus.OK)
        self._send_cors_headers()
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        last_version = -1
        try:
            while True:
                with job.cond:
                    if job.version == last_version:
                        job.cond.wait(timeout=15.0)
                    snapshot = job.to_dict()
                    current_version = job.version

                if current_version != last_version:
                    last_version = current_version
                    chunk = f"data: {json.dumps(snapshot)}\n\n".encode("utf-8")
                    self.wfile.write(chunk)
                    self.wfile.flush()
                else:
                    # Keep-alive comment
                    self.wfile.write(b": keep-alive\n\n")
                    self.wfile.flush()

                if snapshot["status"] in ("done", "error", "cancelled"):
                    break
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _serve_file(self, file_path: Path, inline: bool = False) -> None:
        mime, _ = mimetypes.guess_type(file_path.name)
        if not mime:
            mime = "application/octet-stream"
        size = file_path.stat().st_size
        encoded_name = urllib.parse.quote(file_path.name)
        disposition = "inline" if inline else "attachment"

        range_header = self.headers.get("Range")
        start = 0
        end = size - 1
        status = HTTPStatus.OK

        if range_header and size > 0:
            m = re.match(r"bytes=(\d*)-(\d*)", range_header.strip())
            if m:
                start_str, end_str = m.group(1), m.group(2)
                if start_str:
                    start = int(start_str)
                    end = int(end_str) if end_str else size - 1
                elif end_str:
                    suffix = int(end_str)
                    start = max(0, size - suffix)
                    end = size - 1
                if start > end or start >= size:
                    self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.end_headers()
                    return
                end = min(end, size - 1)
                status = HTTPStatus.PARTIAL_CONTENT

        length = max(0, end - start + 1) if size > 0 else 0
        self.send_response(status)
        self._send_cors_headers()
        self.send_header("Content-Type", mime)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status == HTTPStatus.PARTIAL_CONTENT:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header(
            "Content-Disposition",
            f"{disposition}; filename*=UTF-8''{encoded_name}",
        )
        self.end_headers()

        if length == 0:
            return

        try:
            with file_path.open("rb") as f:
                f.seek(start)
                remaining = length
                while remaining > 0:
                    buf = f.read(min(65536, remaining))
                    if not buf:
                        break
                    self.wfile.write(buf)
                    remaining -= len(buf)
        except (BrokenPipeError, ConnectionResetError):
            pass


def bind_server(host: str, preferred_port: int, allow_fallback: bool) -> ThreadingHTTPServer:
    max_attempts = 20 if allow_fallback else 1
    last_err: Optional[OSError] = None
    for offset in range(max_attempts):
        port = preferred_port + offset
        try:
            return ThreadingHTTPServer((host, port), AppHandler)
        except OSError as exc:
            last_err = exc
            if exc.errno == errno.EADDRINUSE and allow_fallback:
                continue
            raise
    raise last_err if last_err else RuntimeError("Unable to bind server port.")


def main() -> None:
    parser = argparse.ArgumentParser(description="yt-downloader local companion server")
    parser.add_argument("--host", default=os.environ.get("YT_WEBAPP_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--open", action="store_true", help="Open the webapp in the default browser")
    args = parser.parse_args()

    env_port = os.environ.get("YT_WEBAPP_PORT")
    explicit_port = args.port is not None or bool(env_port)
    preferred_port = args.port if args.port is not None else int(env_port or "8787")

    server = bind_server(args.host, preferred_port, allow_fallback=not explicit_port)
    actual_port = server.server_address[1]
    url = f"http://{args.host}:{actual_port}"
    print(f"yt-downloader v{APP_VERSION} running at {url}")
    print(f"Downloads folder: {get_downloads_dir()}")

    if args.open:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
        server.server_close()


if __name__ == "__main__":
    main()
