#!/usr/bin/env python3
"""
Zero-dependency unittest suite for yt-downloader (server.py + index.html).
Runs completely in-process with mocked sockets and subprocess calls.
Python 3.9+ compatible.
"""

from __future__ import annotations

import http.client
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import server  # noqa: E402


class _FakeSocket:
    """In-memory socket double compatible with StreamRequestHandler."""

    def __init__(self, raw_request: bytes) -> None:
        self._rfile = io.BytesIO(raw_request)
        self._wfile = io.BytesIO()

    def makefile(self, mode: str, *args: Any, **kwargs: Any) -> io.BytesIO:
        if "r" in mode:
            return self._rfile
        return self._wfile

    def sendall(self, data: bytes) -> None:
        self._wfile.write(data)

    def send(self, data: bytes) -> int:
        self._wfile.write(data)
        return len(data)

    def close(self) -> None:
        pass

    def response_bytes(self) -> bytes:
        return self._wfile.getvalue()


class _FakeHTTPResponseSocket:
    """Minimal socket adapter so http.client.HTTPResponse can parse raw bytes."""

    def __init__(self, raw_response: bytes) -> None:
        self._buf = io.BytesIO(raw_response)

    def makefile(self, mode: str, *args: Any, **kwargs: Any) -> io.BytesIO:
        return self._buf


class _DummyServer:
    server_name = "127.0.0.1"
    server_port = 8787
    server_address = ("127.0.0.1", 8787)


def dispatch_request(
    method: str,
    path: str,
    body: Optional[bytes] = None,
    json_body: Optional[Any] = None,
    headers: Optional[Dict[str, str]] = None,
) -> Tuple[int, http.client.HTTPMessage, bytes]:
    """Invoke server.AppHandler completely in-process and parse the HTTP response."""
    req_headers: Dict[str, str] = {
        "Host": "127.0.0.1:8787",
        "Connection": "close",
    }
    if headers:
        req_headers.update(headers)

    payload = b""
    if json_body is not None:
        payload = json.dumps(json_body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    elif body is not None:
        payload = body

    if payload or method in ("POST", "PUT", "PATCH"):
        req_headers.setdefault("Content-Length", str(len(payload)))

    lines = [f"{method} {path} HTTP/1.1"]
    for k, v in req_headers.items():
        lines.append(f"{k}: {v}")
    raw_request = ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8") + payload

    sock = _FakeSocket(raw_request)
    with mock.patch.object(server.AppHandler, "log_message", return_value=None):
        server.AppHandler(sock, ("127.0.0.1", 54321), _DummyServer())

    raw_response = sock.response_bytes()
    resp = http.client.HTTPResponse(_FakeHTTPResponseSocket(raw_response))
    resp.begin()
    resp_body = resp.read()
    return resp.status, resp.headers, resp_body


def dispatch_json(
    method: str,
    path: str,
    json_body: Optional[Any] = None,
    headers: Optional[Dict[str, str]] = None,
) -> Tuple[int, http.client.HTTPMessage, Any]:
    status, resp_headers, raw = dispatch_request(
        method, path, json_body=json_body, headers=headers
    )
    parsed = json.loads(raw.decode("utf-8")) if raw else None
    return status, resp_headers, parsed


class _BaseServerTestCase(unittest.TestCase):
    """Preserves config file and global job registry across tests."""

    def setUp(self) -> None:
        self._config_existed = server.CONFIG_FILE.exists()
        self._config_backup = (
            server.CONFIG_FILE.read_bytes() if self._config_existed else None
        )
        with server.JOBS_LOCK:
            self._saved_jobs = dict(server.JOBS)
            server.JOBS.clear()

    def tearDown(self) -> None:
        with server.CONFIG_LOCK:
            if self._config_existed and self._config_backup is not None:
                server.CONFIG_FILE.write_bytes(self._config_backup)
            elif server.CONFIG_FILE.exists():
                server.CONFIG_FILE.unlink()
        with server.JOBS_LOCK:
            server.JOBS.clear()
            server.JOBS.update(self._saved_jobs)


class TestURLValidation(unittest.TestCase):
    """Tests validate_youtube_url and is_playlist_url."""

    def test_valid_youtube_urls(self) -> None:
        valid_urls = [
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "http://youtube.com/watch?v=dQw4w9WgXcQ",
            "https://m.youtube.com/watch?v=dQw4w9WgXcQ",
            "https://youtu.be/dQw4w9WgXcQ",
            "https://www.youtu.be/dQw4w9WgXcQ?t=42",
            "https://music.youtube.com/watch?v=dQw4w9WgXcQ",
            "https://www.youtube.com/shorts/abcDEF12345",
            "https://www.youtube.com/playlist?list=PL1234567890",
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PL1234567890",
            "https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ",
        ]
        for url in valid_urls:
            with self.subTest(url=url):
                self.assertEqual(server.validate_youtube_url(f"  {url}  "), url)

    def test_rejects_invalid_urls_and_flag_injection(self) -> None:
        invalid_urls: List[Any] = [
            "",
            "   ",
            None,
            12345,
            "ftp://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "javascript:alert(1)",
            "file:///etc/passwd",
            "www.youtube.com/watch?v=dQw4w9WgXcQ",
            "https://evil.example.com/watch?v=dQw4w9WgXcQ",
            "https://notyoutube.com/watch?v=dQw4w9WgXcQ",
            "https://youtube.com.evil.com/watch?v=dQw4w9WgXcQ",
            "--exec=touch /tmp/pwned",
            "-o /tmp/evil",
            "https://www.youtube.com/watch?v=abc --exec=id",
            "https://www.youtube.com/watch?v=abc\n--exec=id",
            "https://www.youtube.com/watch?v=abc\x00def",
        ]
        for bad in invalid_urls:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    server.validate_youtube_url(bad)

    def test_is_playlist_url(self) -> None:
        self.assertTrue(
            server.is_playlist_url("https://www.youtube.com/playlist?list=PL123")
        )
        self.assertTrue(
            server.is_playlist_url(
                "https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PL123"
            )
        )
        self.assertTrue(
            server.is_playlist_url("https://music.youtube.com/playlist?list=OLAK5uy")
        )
        self.assertFalse(
            server.is_playlist_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
        )
        self.assertFalse(
            server.is_playlist_url("https://youtu.be/dQw4w9WgXcQ")
        )
        self.assertFalse(
            server.is_playlist_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=")
        )


class TestClipValidationAndCommand(_BaseServerTestCase):
    """Tests clip timestamp parsing, range validation, and build_ytdlp_command."""

    def test_parse_timestamp_seconds_valid(self) -> None:
        cases = [
            ("", None),
            ("   ", None),
            ("0", 0.0),
            ("45", 45.0),
            ("90.5", 90.5),
            ("0:30", 30.0),
            ("1:23.5", 83.5),
            ("12:05.25", 725.25),
            ("1:02:03", 3723.0),
            ("02:59:59.99", 10799.99),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                result = server.parse_timestamp_seconds(raw)
                if expected is None:
                    self.assertIsNone(result)
                else:
                    self.assertAlmostEqual(result, expected, places=2)

    def test_parse_timestamp_seconds_invalid(self) -> None:
        invalid = [
            "abc",
            "-5",
            "1:99",
            "0:60",
            "1:60:00",
            "1:00:60",
            "1:2:3:4",
            "1:23.456",
            ":30",
            "12:",
            "1:23;rm -rf /",
        ]
        for raw in invalid:
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    server.parse_timestamp_seconds(raw)

    def test_validate_clip_range_valid(self) -> None:
        self.assertEqual(server.validate_clip_range("", ""), ("", ""))
        self.assertEqual(server.validate_clip_range("0:15", ""), ("0:15", ""))
        self.assertEqual(server.validate_clip_range("", "1:30"), ("", "1:30"))
        self.assertEqual(server.validate_clip_range("0", "10.5"), ("0", "10.5"))
        self.assertEqual(
            server.validate_clip_range(" 0:10 ", " 1:23.5 "), ("0:10", "1:23.5")
        )
        self.assertEqual(
            server.validate_clip_range("0:59:59", "1:00:00"), ("0:59:59", "1:00:00")
        )

    def test_validate_clip_range_invalid(self) -> None:
        invalid_pairs = [
            ("abc", "1:00"),
            ("0:10", "1:99"),
            ("1:00", "1:00"),
            ("2:00", "1:30"),
            ("90", "1:00"),
            ("", "0"),
            ("", "0:00"),
            (123, "1:00"),  # type: ignore[arg-type]
        ]
        for start, end in invalid_pairs:
            with self.subTest(start=start, end=end):
                with self.assertRaises(ValueError):
                    server.validate_clip_range(start, end)

    def test_build_ytdlp_command_clip_sections(self) -> None:
        url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"

        cmd_no_clip = server.build_ytdlp_command(
            "/usr/local/bin/yt-dlp", "/usr/local/bin/ffmpeg", url, "best_mp4"
        )
        self.assertNotIn("--download-sections", cmd_no_clip)
        self.assertNotIn("--force-keyframes-at-cuts", cmd_no_clip)
        self.assertEqual(cmd_no_clip[-2:], ["--", url])

        cmd_start_only = server.build_ytdlp_command(
            "/usr/local/bin/yt-dlp",
            "/usr/local/bin/ffmpeg",
            url,
            "720",
            clip_start="0:30",
            clip_end="",
        )
        idx = cmd_start_only.index("--download-sections")
        self.assertEqual(cmd_start_only[idx + 1], "*0:30-inf")
        self.assertIn("--force-keyframes-at-cuts", cmd_start_only)

        cmd_end_only = server.build_ytdlp_command(
            "/usr/local/bin/yt-dlp",
            "/usr/local/bin/ffmpeg",
            url,
            "audio_mp3",
            embed_subs=True,
            clip_start="",
            clip_end="1:45",
        )
        idx = cmd_end_only.index("--download-sections")
        self.assertEqual(cmd_end_only[idx + 1], "*0-1:45")
        self.assertIn("--force-keyframes-at-cuts", cmd_end_only)
        # Subtitles should not be requested for audio-only formats
        self.assertNotIn("--embed-subs", cmd_end_only)

        cmd_both = server.build_ytdlp_command(
            "/usr/local/bin/yt-dlp",
            None,
            url,
            "1080",
            embed_subs=True,
            clip_start="0:10",
            clip_end="1:23.5",
        )
        idx = cmd_both.index("--download-sections")
        self.assertEqual(cmd_both[idx + 1], "*0:10-1:23.5")
        self.assertIn("--force-keyframes-at-cuts", cmd_both)
        self.assertIn("--embed-subs", cmd_both)

        with self.assertRaises(ValueError):
            server.build_ytdlp_command(
                "/usr/local/bin/yt-dlp",
                None,
                url,
                "best_mp4",
                clip_start="2:00",
                clip_end="1:00",
            )

    def test_single_download_endpoint_clip_validation(self) -> None:
        # Invalid clip rejected with 400
        status, _, data = dispatch_json(
            "POST",
            "/api/download",
            json_body={
                "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                "format": "best_mp4",
                "clip_start": "2:00",
                "clip_end": "1:00",
            },
        )
        self.assertEqual(status, 400)
        self.assertIn("error", data)

        # Valid clip accepted with 202 and recorded on job dict
        with mock.patch.object(server, "run_download_job", return_value=None):
            status, _, data = dispatch_json(
                "POST",
                "/api/download",
                json_body={
                    "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                    "format": "720",
                    "clip_start": "0:15",
                    "clip_end": "0:45.5",
                },
            )
        self.assertEqual(status, 202)
        self.assertEqual(data["clip_start"], "0:15")
        self.assertEqual(data["clip_end"], "0:45.5")
        self.assertEqual(data["status"], "queued")


class TestPlaylistInfoAndBatchQueue(_BaseServerTestCase):
    """Tests POST /api/info (single + playlist) and POST /api/download-batch."""

    def test_info_single_video_and_has_playlist(self) -> None:
        fake_video = {
            "id": "dQw4w9WgXcQ",
            "title": "Demo Video",
            "uploader": "Demo Channel",
            "duration": 212,
            "view_count": 1000,
            "upload_date": "20240101",
            "thumbnail": "https://i.ytimg.com/vi/dQw4w9WgXcQ/maxresdefault.jpg",
            "webpage_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "formats": [
                {"height": 1080, "vcodec": "avc1"},
                {"height": 720, "vcodec": "avc1"},
                {"height": None, "vcodec": "none"},
            ],
        }
        fake_res = mock.Mock(returncode=0, stdout=json.dumps(fake_video), stderr="")

        with mock.patch.object(server, "find_binary", return_value="/usr/local/bin/yt-dlp"), \
             mock.patch.object(server.subprocess, "run", return_value=fake_res) as mock_run:
            status, _, data = dispatch_json(
                "POST",
                "/api/info",
                json_body={
                    "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PL999",
                    "allow_playlist": False,
                },
            )

        self.assertEqual(status, 200)
        self.assertFalse(data["is_playlist"])
        self.assertTrue(data["has_playlist"])
        self.assertEqual(data["id"], "dQw4w9WgXcQ")
        self.assertEqual(data["duration_string"], "3:32")
        self.assertEqual(data["available_heights"], [1080, 720, 480, 360])
        called_cmd = mock_run.call_args[0][0]
        self.assertIn("--no-playlist", called_cmd)
        self.assertIn("--dump-single-json", called_cmd)

    def test_info_playlist_flat_json_and_thumbnail_fallback(self) -> None:
        fake_playlist = {
            "_type": "playlist",
            "id": "PL12345",
            "title": "My Test Playlist",
            "uploader": "Playlist Creator",
            "entries": [
                {
                    "id": "vid00000001",
                    "title": "First Entry",
                    "duration": 95,
                    "uploader": "Entry Channel 1",
                    "thumbnail": "https://i.ytimg.com/vi/vid00000001/custom.jpg",
                },
                {
                    "id": "vid00000002",
                    "title": "Second Entry Missing Thumb",
                    "duration": 3665,
                },
            ],
        }
        fake_res = mock.Mock(returncode=0, stdout=json.dumps(fake_playlist), stderr="")

        with mock.patch.object(server, "find_binary", return_value="/usr/local/bin/yt-dlp"), \
             mock.patch.object(server.subprocess, "run", return_value=fake_res) as mock_run:
            status, _, data = dispatch_json(
                "POST",
                "/api/info",
                json_body={
                    "url": "https://www.youtube.com/playlist?list=PL12345",
                    "allow_playlist": True,
                },
            )

        self.assertEqual(status, 200)
        self.assertTrue(data["is_playlist"])
        self.assertEqual(data["id"], "PL12345")
        self.assertEqual(data["title"], "My Test Playlist")
        self.assertEqual(data["count"], 2)
        self.assertEqual(len(data["entries"]), 2)

        first, second = data["entries"]
        self.assertEqual(first["url"], "https://www.youtube.com/watch?v=vid00000001")
        self.assertEqual(first["duration_string"], "1:35")
        self.assertEqual(
            first["thumbnail"], "https://i.ytimg.com/vi/vid00000001/custom.jpg"
        )

        self.assertEqual(second["url"], "https://www.youtube.com/watch?v=vid00000002")
        self.assertEqual(second["duration_string"], "1:01:05")
        self.assertEqual(second["uploader"], "Playlist Creator")
        self.assertEqual(
            second["thumbnail"], "https://i.ytimg.com/vi/vid00000002/hqdefault.jpg"
        )

        called_cmd = mock_run.call_args[0][0]
        self.assertIn("--flat-playlist", called_cmd)
        self.assertIn("--dump-single-json", called_cmd)
        self.assertIn("--playlist-end", called_cmd)
        self.assertIn("50", called_cmd)

    def test_info_invalid_url_and_timeout(self) -> None:
        status, _, data = dispatch_json(
            "POST", "/api/info", json_body={"url": "--exec=id"}
        )
        self.assertEqual(status, 400)
        self.assertIn("error", data)

        with mock.patch.object(server, "find_binary", return_value="/usr/local/bin/yt-dlp"), \
             mock.patch.object(
                 server.subprocess,
                 "run",
                 side_effect=server.subprocess.TimeoutExpired(cmd=["yt-dlp"], timeout=35),
             ):
            status, _, data = dispatch_json(
                "POST",
                "/api/info",
                json_body={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"},
            )
        self.assertEqual(status, 504)
        self.assertIn("error", data)

    def test_download_batch_accepts_plain_urls_list(self) -> None:
        with mock.patch.object(server, "run_download_job", return_value=None):
            status, _, data = dispatch_json(
                "POST",
                "/api/download-batch",
                json_body={
                    "urls": [
                        "https://youtu.be/vid00000001",
                        "   ",
                        "https://music.youtube.com/watch?v=vid00000002",
                    ],
                    "format": "audio_m4a",
                },
            )
        self.assertEqual(status, 202)
        self.assertEqual(len(data["jobs"]), 2)
        self.assertEqual(data["jobs"][0]["format"], "audio_m4a")
        self.assertEqual(data["jobs"][0]["status"], "queued")

    def test_progress_sse_and_unknown_job_404(self) -> None:
        status, _, _ = dispatch_json("GET", "/api/progress/nonexistent")
        self.assertEqual(status, 404)
        status, _, _ = dispatch_json("POST", "/api/cancel/nonexistent")
        self.assertEqual(status, 404)

        job = server.DownloadJob(
            job_id="donejob123",
            url="https://youtu.be/dQw4w9WgXcQ",
            fmt="best_mp4",
            status="done",
            percent=100.0,
            message="Download complete!",
            clip_start="0:05",
            clip_end="0:15",
        )
        with server.JOBS_LOCK:
            server.JOBS[job.job_id] = job

        st, hdrs, body = dispatch_request("GET", "/api/progress/donejob123")
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("Content-Type"), "text/event-stream")
        text = body.decode("utf-8")
        self.assertTrue(text.startswith("data: "))
        payload = json.loads(text[len("data: ") :].strip())
        self.assertEqual(payload["status"], "done")
        self.assertEqual(payload["clip_start"], "0:05")
        self.assertEqual(payload["clip_end"], "0:15")

    def test_download_batch_validation_errors(self) -> None:
        # Empty batch
        status, _, data = dispatch_json("POST", "/api/download-batch", json_body={})
        self.assertEqual(status, 400)
        self.assertIn("error", data)

        # Empty list
        status, _, _ = dispatch_json(
            "POST", "/api/download-batch", json_body={"urls": ["", "   "]}
        )
        self.assertEqual(status, 400)

        # Too many URLs (> 50)
        too_many = [
            f"https://www.youtube.com/watch?v=vid{i:08d}" for i in range(51)
        ]
        status, _, data = dispatch_json(
            "POST", "/api/download-batch", json_body={"urls": too_many}
        )
        self.assertEqual(status, 400)
        self.assertIn("50", data["error"])

        # Bad URL in batch
        status, _, _ = dispatch_json(
            "POST",
            "/api/download-batch",
            json_body={
                "urls": [
                    "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                    "https://evil.example.com/bad",
                ]
            },
        )
        self.assertEqual(status, 400)

        # Bad clip range in batch
        status, _, _ = dispatch_json(
            "POST",
            "/api/download-batch",
            json_body={
                "items": [
                    {"url": "https://youtu.be/dQw4w9WgXcQ", "title": "Song 1"}
                ],
                "clip_start": "1:00",
                "clip_end": "0:30",
            },
        )
        self.assertEqual(status, 400)

        # Bad format in batch
        status, _, _ = dispatch_json(
            "POST",
            "/api/download-batch",
            json_body={
                "urls": ["https://youtu.be/dQw4w9WgXcQ"],
                "format": "invalid_fmt",
            },
        )
        self.assertEqual(status, 400)

    def test_download_batch_202_bounded_concurrency_and_queued_cancel(self) -> None:
        """
        Verifies:
        - POST /api/download-batch returns 202 with queued jobs
        - At most MAX_CONCURRENT_DOWNLOADS (2) run concurrently
        - Cancelling a queued job prevents subprocess.Popen from ever running for it
        """
        active_lock = threading.Lock()
        active_count = 0
        max_seen_active = 0
        started_urls: List[str] = []
        two_active_event = threading.Event()
        release_event = threading.Event()
        all_done_barrier_count = 0

        class _FakePopen:
            def __init__(self, cmd: List[str], **kwargs: Any) -> None:
                nonlocal active_count, max_seen_active
                self.url = cmd[-1]
                self._terminated = False
                with active_lock:
                    active_count += 1
                    if active_count > max_seen_active:
                        max_seen_active = active_count
                    started_urls.append(self.url)
                    if active_count >= 2:
                        two_active_event.set()
                self.stdout = self._iter_lines()

            def _iter_lines(self):
                release_event.wait(timeout=5.0)
                yield "PROGRESS|50.0%|1.0MiB/s|00:01|512KiB|1MiB\n"
                yield "PROGRESS|100.0%|1.0MiB/s|00:00|1MiB|1MiB\n"

            def poll(self) -> Optional[int]:
                return 0 if release_event.is_set() else None

            def terminate(self) -> None:
                self._terminated = True
                release_event.set()

            def wait(self) -> int:
                nonlocal active_count, all_done_barrier_count
                with active_lock:
                    active_count -= 1
                    all_done_barrier_count += 1
                return 1 if self._terminated else 0

        fresh_sem = threading.Semaphore(server.MAX_CONCURRENT_DOWNLOADS)
        urls = [
            "https://www.youtube.com/watch?v=batch000001",
            "https://www.youtube.com/watch?v=batch000002",
            "https://www.youtube.com/watch?v=batch000003",
            "https://www.youtube.com/watch?v=batch000004",
        ]

        with mock.patch.object(server, "DOWNLOAD_SEMAPHORE", fresh_sem), \
             mock.patch.object(server, "find_binary", return_value="/usr/local/bin/yt-dlp"), \
             mock.patch.object(server.subprocess, "Popen", side_effect=_FakePopen):
            status, _, data = dispatch_json(
                "POST",
                "/api/download-batch",
                json_body={
                    "items": [{"url": u, "title": f"Track {i}"} for i, u in enumerate(urls)],
                    "format": "audio_mp3",
                    "clip_start": "0:05",
                    "clip_end": "0:20",
                },
            )
            self.assertEqual(status, 202)
            self.assertEqual(len(data["jobs"]), 4)
            for j in data["jobs"]:
                self.assertEqual(j["status"], "queued")
                self.assertEqual(j["clip_start"], "0:05")
                self.assertEqual(j["clip_end"], "0:20")

            # Wait until 2 slots are actively inside Popen
            self.assertTrue(
                two_active_event.wait(timeout=3.0),
                "Expected 2 jobs to start concurrently",
            )
            # Small pause to ensure 3rd/4th do not slip past semaphore
            time.sleep(0.15)
            self.assertEqual(max_seen_active, 2)

            # Find a job that is still queued and cancel it before slots free up
            queued_job_id: Optional[str] = None
            queued_url: Optional[str] = None
            with server.JOBS_LOCK:
                for j_dict in data["jobs"]:
                    job_obj = server.JOBS[j_dict["job_id"]]
                    if job_obj.status == "queued":
                        queued_job_id = job_obj.job_id
                        queued_url = job_obj.url
                        break

            self.assertIsNotNone(queued_job_id, "Expected at least one queued job")
            cancel_status, _, cancel_data = dispatch_json(
                "POST", f"/api/cancel/{queued_job_id}"
            )
            self.assertEqual(cancel_status, 200)
            self.assertTrue(cancel_data["ok"])

            # Release the running jobs so remaining non-cancelled queued job completes
            release_event.set()

            deadline = time.time() + 5.0
            while time.time() < deadline:
                with server.JOBS_LOCK:
                    statuses = [
                        server.JOBS[j["job_id"]].status for j in data["jobs"]
                    ]
                if all(s in ("done", "cancelled", "error") for s in statuses):
                    break
                time.sleep(0.05)

            with server.JOBS_LOCK:
                final_statuses = {
                    server.JOBS[j["job_id"]].url: server.JOBS[j["job_id"]].status
                    for j in data["jobs"]
                }

        self.assertEqual(max_seen_active, 2)
        self.assertEqual(final_statuses[queued_url], "cancelled")
        self.assertNotIn(queued_url, started_urls)
        done_count = sum(1 for s in final_statuses.values() if s == "done")
        self.assertEqual(done_count, 3)


class TestCustomDownloadFolderAndFiles(_BaseServerTestCase):
    """Tests GET/POST /api/config, path safety, /api/files, HTTP 206 Range, and DELETE."""

    def setUp(self) -> None:
        super().setUp()
        # Start from clean default config
        if server.CONFIG_FILE.exists():
            server.CONFIG_FILE.unlink()
        # Create a temporary directory strictly inside Path.home()
        self._temp_home_dir = Path(
            tempfile.mkdtemp(prefix=".yt_dl_test_", dir=str(Path.home()))
        )

    def tearDown(self) -> None:
        try:
            if self._temp_home_dir.exists():
                shutil.rmtree(self._temp_home_dir)
        finally:
            super().tearDown()

    def test_config_get_set_tilde_reject_outside_home_and_reset(self) -> None:
        # Initial default config
        status, _, cfg = dispatch_json("GET", "/api/config")
        self.assertEqual(status, 200)
        self.assertFalse(cfg["is_custom"])
        self.assertEqual(
            Path(cfg["downloads_dir"]).resolve(),
            server.DEFAULT_DOWNLOADS_DIR.resolve(),
        )

        # Reject paths outside Path.home()
        outside_paths = ["/etc", "/var"]
        tmp_resolved = Path("/tmp").resolve()
        if not server._is_within_home(tmp_resolved):
            outside_paths.append("/tmp")

        for outside in outside_paths:
            with self.subTest(outside=outside):
                status, _, err = dispatch_json(
                    "POST", "/api/config", json_body={"downloads_dir": outside}
                )
                self.assertEqual(status, 400)
                self.assertIn("home", err["error"].lower())

        # Reject missing downloads_dir field
        status, _, _ = dispatch_json("POST", "/api/config", json_body={})
        self.assertEqual(status, 400)

        # Reject path pointing to an existing regular file inside home
        dummy_file = self._temp_home_dir / "not_a_dir.txt"
        dummy_file.write_text("hi", encoding="utf-8")
        status, _, _ = dispatch_json(
            "POST", "/api/config", json_body={"downloads_dir": str(dummy_file)}
        )
        self.assertEqual(status, 400)

        # Set a new custom directory using ~/ expansion (auto-created if missing)
        rel_from_home = self._temp_home_dir.relative_to(Path.home().resolve())
        nested_tilde = f"~/{rel_from_home}/custom_sub"
        status, _, updated = dispatch_json(
            "POST", "/api/config", json_body={"downloads_dir": nested_tilde}
        )
        self.assertEqual(status, 200)
        self.assertTrue(updated["ok"])
        self.assertTrue(updated["is_custom"])
        expected_custom = (self._temp_home_dir / "custom_sub").resolve()
        self.assertEqual(Path(updated["downloads_dir"]).resolve(), expected_custom)
        self.assertTrue(expected_custom.is_dir())
        self.assertTrue(server.CONFIG_FILE.is_file())

        # Verify GET /api/config, GET /api/health, and build_ytdlp_command reflect custom folder
        status, _, cfg2 = dispatch_json("GET", "/api/config")
        self.assertEqual(status, 200)
        self.assertTrue(cfg2["is_custom"])
        self.assertEqual(Path(cfg2["downloads_dir"]).resolve(), expected_custom)

        status, _, health = dispatch_json("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(Path(health["downloads_dir"]).resolve(), expected_custom)

        cmd = server.build_ytdlp_command(
            "/usr/local/bin/yt-dlp",
            None,
            "https://youtu.be/dQw4w9WgXcQ",
            "best_mp4",
        )
        out_idx = cmd.index("-o")
        self.assertTrue(cmd[out_idx + 1].startswith(str(expected_custom)))

        # Setting exact default folder clears custom state
        status, _, exact_default = dispatch_json(
            "POST",
            "/api/config",
            json_body={"downloads_dir": str(server.DEFAULT_DOWNLOADS_DIR)},
        )
        self.assertEqual(status, 200)
        self.assertFalse(exact_default["is_custom"])
        self.assertFalse(server.CONFIG_FILE.exists())

        # Re-set custom then reset back to default using empty string
        dispatch_json(
            "POST", "/api/config", json_body={"downloads_dir": str(expected_custom)}
        )
        status, _, reset = dispatch_json(
            "POST", "/api/config", json_body={"downloads_dir": ""}
        )
        self.assertEqual(status, 200)
        self.assertTrue(reset["ok"])
        self.assertFalse(reset["is_custom"])
        self.assertEqual(
            Path(reset["downloads_dir"]).resolve(),
            server.DEFAULT_DOWNLOADS_DIR.resolve(),
        )
        self.assertFalse(server.CONFIG_FILE.exists())

    def test_files_listing_range_streaming_delete_and_traversal_rejection(self) -> None:
        custom_dir = self._temp_home_dir / "library"
        status, _, _ = dispatch_json(
            "POST", "/api/config", json_body={"downloads_dir": str(custom_dir)}
        )
        self.assertEqual(status, 200)

        # Populate active custom folder with a valid media file + ignored temp/hidden files
        sample_name = "Test Clip [abc123].mp4"
        sample_bytes = b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
        (custom_dir / sample_name).write_bytes(sample_bytes)
        (custom_dir / ".hidden.mp4").write_bytes(b"hidden")
        (custom_dir / "partial.mp4.part").write_bytes(b"partial")

        # Symlink pointing outside active folder must be rejected by safe_download_path
        escape_link = custom_dir / "escape.py"
        escape_link.symlink_to(BASE_DIR / "server.py")

        # /api/files lists only the valid file
        status, _, files_resp = dispatch_json("GET", "/api/files")
        self.assertEqual(status, 200)
        names = [f["name"] for f in files_resp["files"]]
        self.assertIn(sample_name, names)
        self.assertNotIn(".hidden.mp4", names)
        self.assertNotIn("partial.mp4.part", names)

        # Path traversal rejections (both GET and DELETE)
        for bad_name in ("../server.py", "..%2Fserver.py", "escape.py", "."):
            with self.subTest(bad_name=bad_name):
                self.assertIsNone(server.safe_download_path(bad_name))
                st, _, _ = dispatch_request("GET", f"/api/file/{bad_name}")
                self.assertEqual(st, 404)
                st_del, _, _ = dispatch_request("DELETE", f"/api/file/{bad_name}")
                self.assertEqual(st_del, 404)
        self.assertTrue((BASE_DIR / "server.py").is_file())

        encoded_name = "Test%20Clip%20%5Babc123%5D.mp4"

        # Full file GET (200)
        st, hdrs, body = dispatch_request("GET", f"/api/file/{encoded_name}")
        self.assertEqual(st, 200)
        self.assertEqual(body, sample_bytes)
        self.assertEqual(hdrs.get("Accept-Ranges"), "bytes")
        self.assertIn("attachment", hdrs.get("Content-Disposition") or "")

        # Inline GET (?inline=1)
        st, hdrs, body = dispatch_request("GET", f"/api/file/{encoded_name}?inline=1")
        self.assertEqual(st, 200)
        self.assertIn("inline", hdrs.get("Content-Disposition") or "")

        # HTTP 206 Range request (explicit start-end)
        st, hdrs, body = dispatch_request(
            "GET",
            f"/api/file/{encoded_name}",
            headers={"Range": "bytes=4-11"},
        )
        self.assertEqual(st, 206)
        self.assertEqual(body, sample_bytes[4:12])
        self.assertEqual(
            hdrs.get("Content-Range"), f"bytes 4-11/{len(sample_bytes)}"
        )
        self.assertEqual(hdrs.get("Content-Length"), "8")

        # HTTP 206 Suffix Range request (bytes=-5)
        st, hdrs, body = dispatch_request(
            "GET",
            f"/api/file/{encoded_name}",
            headers={"Range": "bytes=-5"},
        )
        self.assertEqual(st, 206)
        self.assertEqual(body, sample_bytes[-5:])

        # HTTP 416 Unsatisfiable Range
        st, hdrs, _ = dispatch_request(
            "GET",
            f"/api/file/{encoded_name}",
            headers={"Range": "bytes=9999-10000"},
        )
        self.assertEqual(st, 416)
        self.assertEqual(hdrs.get("Content-Range"), f"bytes */{len(sample_bytes)}")

        # DELETE file in active folder
        st, _, del_data = dispatch_json("DELETE", f"/api/file/{encoded_name}")
        self.assertEqual(st, 200)
        self.assertTrue(del_data["ok"])
        self.assertFalse((custom_dir / sample_name).exists())

        # Subsequent GET returns 404
        st, _, _ = dispatch_request("GET", f"/api/file/{encoded_name}")
        self.assertEqual(st, 404)


class TestCORSAndPrivateNetworkAccess(_BaseServerTestCase):
    """Tests CORS and Private Network Access headers on preflight and API responses."""

    def test_options_preflight_trusted_origin_with_pna(self) -> None:
        st, hdrs, body = dispatch_request(
            "OPTIONS",
            "/api/config",
            headers={
                "Origin": "https://typerod.github.io",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "Content-Type",
                "Access-Control-Request-Private-Network": "true",
            },
        )
        self.assertEqual(st, 204)
        self.assertEqual(body, b"")
        self.assertEqual(
            hdrs.get("Access-Control-Allow-Origin"), "https://typerod.github.io"
        )
        self.assertEqual(hdrs.get("Access-Control-Allow-Private-Network"), "true")
        self.assertIn("POST", hdrs.get("Access-Control-Allow-Methods") or "")
        self.assertIn("DELETE", hdrs.get("Access-Control-Allow-Methods") or "")
        self.assertEqual(hdrs.get("Access-Control-Allow-Headers"), "Content-Type")
        self.assertEqual(hdrs.get("Vary"), "Origin")

    def test_loopback_origin_allowed(self) -> None:
        st, hdrs, _ = dispatch_request(
            "GET",
            "/api/health",
            headers={"Origin": "http://127.0.0.1:8787"},
        )
        self.assertEqual(st, 200)
        self.assertEqual(
            hdrs.get("Access-Control-Allow-Origin"), "http://127.0.0.1:8787"
        )

    def test_untrusted_origin_rejected_no_cors_headers(self) -> None:
        st, hdrs, _ = dispatch_request(
            "OPTIONS",
            "/api/download-batch",
            headers={
                "Origin": "https://evil.example.com",
                "Access-Control-Request-Private-Network": "true",
            },
        )
        self.assertEqual(st, 204)
        self.assertIsNone(hdrs.get("Access-Control-Allow-Origin"))
        self.assertIsNone(hdrs.get("Access-Control-Allow-Private-Network"))

        st2, hdrs2, _ = dispatch_request(
            "GET",
            "/api/config",
            headers={"Origin": "https://evil.example.com"},
        )
        self.assertEqual(st2, 200)
        self.assertIsNone(hdrs2.get("Access-Control-Allow-Origin"))


class TestIndexHtmlSanity(unittest.TestCase):
    """Basic sanity checks on index.html UI wiring and branding."""

    def test_index_html_required_endpoints_controls_and_branding(self) -> None:
        html_path = BASE_DIR / "index.html"
        self.assertTrue(html_path.is_file(), "index.html must exist")
        content = html_path.read_text(encoding="utf-8")

        # Zero remaining legacy TubeFetch references
        self.assertNotIn(
            "tubefetch",
            content.lower(),
            "Found unexpected legacy TubeFetch reference in index.html",
        )

        # Required upgraded API endpoints, fields, and key UI IDs
        required_tokens = [
            "/api/config",
            "/api/download-batch",
            "/api/info",
            "/api/download",
            "clip_start",
            "clip_end",
            "allow_playlist",
            "--download-sections",
            "--force-keyframes-at-cuts",
            "playlistPanel",
            "batchModeArea",
            "folderSettingsBar",
            "downloadsPathLabel",
            "job-badge.queued",
        ]
        for token in required_tokens:
            with self.subTest(token=token):
                self.assertIn(token, content)

        # Verify GET / serves index.html cleanly
        st, hdrs, body = dispatch_request("GET", "/")
        self.assertEqual(st, 200)
        self.assertIn("text/html", hdrs.get("Content-Type") or "")
        self.assertEqual(body.decode("utf-8"), content)

        # Basic HTML structure check
        self.assertIn("<!DOCTYPE html>", content)
        self.assertIn("<script>", content)
        self.assertIn("</script>", content)
        self.assertIn("</html>", content)


if __name__ == "__main__":
    unittest.main()
