from __future__ import annotations

import contextlib
import io
import re
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

import sjtudlp


PAYLOAD = bytes((index * 37 + 11) % 256 for index in range(64 * 1024))
ETAG = '"range-test-etag"'
LAST_MODIFIED = "Wed, 16 Sep 2026 21:37:52 GMT"


class _ServerState:
    lock = threading.Lock()
    active = 0
    max_active = 0
    delay = 0.0
    requests: list[tuple[str, int, int]] = []
    fail_once_starts: set[int] = set()
    reject_paths: set[str] = set()
    stop_event: threading.Event | None = None
    completed_requests = 0
    stop_after = 0

    @classmethod
    def reset(cls) -> None:
        with cls.lock:
            cls.active = 0
            cls.max_active = 0
            cls.delay = 0.0
            cls.requests = []
            cls.fail_once_starts = set()
            cls.reject_paths = set()
            cls.stop_event = None
            cls.completed_requests = 0
            cls.stop_after = 0


class RangeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass

    def _empty(self, status: int) -> None:
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

    def do_GET(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        header = self.headers.get("Range") or ""
        match = re.fullmatch(r"bytes=(\d+)-(\d+)", header)
        if not match:
            self._empty(400)
            return
        start, end = int(match.group(1)), int(match.group(2))

        with _ServerState.lock:
            _ServerState.requests.append((path, start, end))
            if path in _ServerState.reject_paths:
                reject = True
                fail = False
            elif start in _ServerState.fail_once_starts:
                _ServerState.fail_once_starts.remove(start)
                reject = False
                fail = True
            else:
                reject = False
                fail = False
            if not reject and not fail:
                _ServerState.active += 1
                _ServerState.max_active = max(
                    _ServerState.max_active, _ServerState.active
                )

        if reject:
            self._empty(403)
            return
        if fail:
            self._empty(500)
            return
        if start < 0 or start > end or end >= len(PAYLOAD):
            with _ServerState.lock:
                _ServerState.active -= 1
            self._empty(416)
            return

        try:
            delay = _ServerState.delay
            if delay:
                time.sleep(delay)
            body = PAYLOAD[start : end + 1]
            self.send_response(206)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(body)))
            self.send_header(
                "Content-Range", f"bytes {start}-{end}/{len(PAYLOAD)}"
            )
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("ETag", ETAG)
            self.send_header("Last-Modified", LAST_MODIFIED)
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            self.close_connection = True
            with _ServerState.lock:
                _ServerState.active -= 1
                _ServerState.completed_requests += 1
                if (
                    _ServerState.stop_event is not None
                    and _ServerState.completed_requests >= _ServerState.stop_after
                ):
                    _ServerState.stop_event.set()


class IntervalPlanningTests(unittest.TestCase):
    def test_intervals_validate_and_merge(self) -> None:
        raw = [[10, 20], [0, 5], [4, 12], [-1, 3], [30, 90], ["x", 4], [25, 25]]
        # Out-of-bounds intervals are discarded rather than silently clipped.
        self.assertEqual(sjtudlp.normalize_intervals(raw, 40), [(0, 20)])
        self.assertEqual(
            sjtudlp.normalize_intervals([[30, 40]], 40), [(30, 40)]
        )
        self.assertEqual(sjtudlp.normalize_intervals("not-a-list", 40), [])

    def test_pending_ranges_fill_gaps_in_bounded_chunks(self) -> None:
        completed = [(0, 10), (20, 25)]
        self.assertEqual(
            sjtudlp.pending_ranges(completed, 35, 8),
            [(10, 18), (18, 20), (25, 33), (33, 35)],
        )
        self.assertEqual(sjtudlp.pending_ranges([(0, 35)], 35, 8), [])

    def test_pending_tasks_are_interleaved_across_files(self) -> None:
        first = SimpleNamespace(pending=[(0, 10), (10, 20)])
        second = SimpleNamespace(pending=[(100, 110)])
        tasks = sjtudlp.interleave_pending([first, second])
        self.assertEqual(
            tasks,
            [(first, 0, 10), (second, 100, 110), (first, 10, 20)],
        )

    def test_cli_has_concurrency_defaults_and_validates_jobs(self) -> None:
        parser = sjtudlp.build_parser()
        args = parser.parse_args(["download", "8333", "--pick", "1"])
        self.assertEqual(args.jobs, sjtudlp.DEFAULT_JOBS)
        self.assertEqual(args.chunk_mib, 8)
        self.assertGreater(sjtudlp.DEFAULT_JOBS, 1)
        parsed = parser.parse_args(
            ["download", "8333", "--pick", "1", "--jobs", "64", "--chunk-mib", "2"]
        )
        self.assertEqual((parsed.jobs, parsed.chunk_mib), (64, 2))
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                parser.parse_args(
                    ["download", "8333", "--pick", "1", "--jobs", "0"]
                )


class ApiRetryTests(unittest.TestCase):
    def test_transient_api_errors_are_retried(self) -> None:
        client = sjtudlp.ResourceClient("dummy")
        calls: list[str] = []

        def fake_once(path: str, params: object, headers: object) -> dict:
            calls.append(path)
            if len(calls) < 3:
                raise sjtudlp._TransientApiError(
                    "status=500：请求过于频繁，请稍后再试"
                )
            return {"status": 200, "data": {"ok": True}}

        with patch.object(client, "_request_json_once", side_effect=fake_once):
            with patch.object(client, "_pace_api", lambda: None):
                with patch.object(sjtudlp, "API_RETRY_BASE_DELAY", 0.0):
                    payload = client.get_json("/v1/test", {})
        self.assertEqual(payload["data"], {"ok": True})
        self.assertEqual(len(calls), 3)

    def test_throttled_payload_status_is_detected_and_bounded(self) -> None:
        class FakeResponse:
            status_code = 200
            headers: dict[str, str] = {}

            def json(self) -> dict:
                return {"status": 500, "message": "请求过于频繁，请稍后再试"}

        class FakeSession:
            def __init__(self) -> None:
                self.calls = 0

            def get(self, *args: object, **kwargs: object) -> FakeResponse:
                self.calls += 1
                return FakeResponse()

        client = sjtudlp.ResourceClient("dummy")
        fake_session = FakeSession()
        client._local.session = fake_session
        with patch.object(client, "_pace_api", lambda: None):
            with patch.object(sjtudlp, "API_RETRY_BASE_DELAY", 0.0):
                with self.assertRaises(sjtudlp.SjtuError) as context:
                    client.get_json("/v1/test", {})
        self.assertEqual(fake_session.calls, sjtudlp.API_MAX_ATTEMPTS)
        self.assertIn("暂时不可用", str(context.exception))


class RangeDownloaderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), RangeHandler)
        cls.server.daemon_threads = True
        cls.thread = threading.Thread(
            target=cls.server.serve_forever, daemon=True, name="range-test-server"
        )
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=3)

    def setUp(self) -> None:
        _ServerState.reset()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)
        self.target = self.root / "video.mp4"

    def make_job(
        self,
        *,
        path: str = "/video.mp4",
        chunk_size: int = 4096,
        target: Path | None = None,
        url: str | None = None,
        refresh_callback: object = None,
    ) -> sjtudlp.RangeDownloadJob:
        return sjtudlp.RangeDownloadJob(
            tag="#1 courseId=1",
            subject="测试课程",
            start_time="2026-01-01 00:00:00",
            label="视角1/教师1",
            view_num=1,
            url=url or self.base + path,
            target=target or self.target,
            size=len(PAYLOAD),
            etag=ETAG,
            last_modified=LAST_MODIFIED,
            chunk_size=chunk_size,
            refresh_callback=refresh_callback,
        )

    def quiet(self):
        return contextlib.ExitStack()

    def run_job(
        self,
        job: sjtudlp.RangeDownloadJob,
        workers: int = 4,
        stop_event: threading.Event | None = None,
    ) -> None:
        event = stop_event or threading.Event()
        sjtudlp.run_concurrent_range_jobs([job], workers=workers, stop_event=event)

    def test_downloads_ranges_concurrently_and_finalizes(self) -> None:
        _ServerState.delay = 0.04
        job = self.make_job()
        job.prepare()
        self.assertTrue(job.part_path.is_file())
        self.assertEqual(job.part_path.stat().st_size, len(PAYLOAD))
        self.assertEqual(len(job.pending), len(PAYLOAD) // 4096)
        self.assertFalse(self.target.exists())

        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(
            io.StringIO()
        ):
            self.run_job(job, workers=4)
            self.assertGreaterEqual(_ServerState.max_active, 2)
            self.assertLessEqual(_ServerState.max_active, 4)
            job.finalize()

        self.assertEqual(self.target.read_bytes(), PAYLOAD)
        self.assertTrue(job.is_complete())
        self.assertFalse(job.part_path.exists())
        self.assertFalse(job.state_path.exists())
        self.assertEqual(len(_ServerState.requests), len(PAYLOAD) // 4096)
        self.assertEqual(
            sum(end - start + 1 for _, start, end in _ServerState.requests),
            len(PAYLOAD),
        )

    def test_resumes_legacy_contiguous_part_prefix_without_redownloading_it(
        self,
    ) -> None:
        prefix = 5000
        job = self.make_job()
        job.part_path.parent.mkdir(parents=True, exist_ok=True)
        job.part_path.write_bytes(PAYLOAD[:prefix])

        job.prepare()
        self.assertEqual(job.bytes_done, prefix)
        self.assertEqual(job.pending[0][0], prefix)
        self.assertEqual(sum(end - start for start, end in job.pending), len(PAYLOAD) - prefix)

        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(
            io.StringIO()
        ):
            self.run_job(job, workers=4)
            job.finalize()

        self.assertEqual(self.target.read_bytes(), PAYLOAD)
        self.assertTrue(all(start >= prefix for _, start, _ in _ServerState.requests))
        self.assertEqual(
            sum(end - start + 1 for _, start, end in _ServerState.requests),
            len(PAYLOAD) - prefix,
        )

    def test_progress_state_resumes_after_an_interrupted_run(self) -> None:
        stop_event = threading.Event()
        _ServerState.delay = 0.05
        first = self.make_job()
        original_mark = first.mark_complete

        def mark_and_stop(start: int, end: int) -> None:
            original_mark(start, end)
            stop_event.set()

        first.mark_complete = mark_and_stop  # type: ignore[method-assign]
        first.prepare()
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(
            io.StringIO()
        ):
            self.run_job(first, workers=1, stop_event=stop_event)

        self.assertFalse(first.is_complete())
        self.assertGreater(first.bytes_done, 0)
        self.assertLess(first.bytes_done, len(PAYLOAD))
        saved = list(first.completed)
        saved_requests_done = sum(
            end - start + 1 for _, start, end in _ServerState.requests
        )
        self.assertGreaterEqual(saved_requests_done, first.bytes_done)

        _ServerState.requests = []
        _ServerState.max_active = 0
        _ServerState.completed_requests = 0
        _ServerState.delay = 0.0

        second = self.make_job()
        second.prepare()
        self.assertEqual(second.completed, saved)
        self.assertGreater(second.bytes_done, 0)
        self.assertLess(second.bytes_done, len(PAYLOAD))
        for start, end in _ServerState.requests:
            for done_start, done_end in saved:
                self.assertTrue(end < done_start or start >= done_end)
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(
            io.StringIO()
        ):
            self.run_job(second, workers=4)
            second.finalize()
        self.assertEqual(self.target.read_bytes(), PAYLOAD)

    def test_retries_a_transient_500_then_succeeds(self) -> None:
        _ServerState.fail_once_starts.add(4096)
        job = self.make_job()
        job.prepare()
        with patch.object(sjtudlp, "RETRY_BASE_DELAY", 0.01):
            with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(
                io.StringIO()
            ):
                self.run_job(job, workers=2)
                job.finalize()
        self.assertEqual(self.target.read_bytes(), PAYLOAD)
        self.assertGreaterEqual(
            sum(1 for _, start, _ in _ServerState.requests if start == 4096), 2
        )

    def test_refreshes_an_expired_signed_url_once_for_all_workers(self) -> None:
        _ServerState.reject_paths.add("/expired.mp4")
        calls = {"count": 0}

        def refresh() -> str:
            with _ServerState.lock:
                calls["count"] += 1
            return self.base + "/video.mp4"

        job = self.make_job(url=self.base + "/expired.mp4", refresh_callback=refresh)
        job.prepare()
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(
            io.StringIO()
        ):
            self.run_job(job, workers=4)
            job.finalize()
        self.assertEqual(self.target.read_bytes(), PAYLOAD)
        self.assertEqual(calls["count"], 1)
        self.assertEqual(job.refresh_count, 1)

    def test_full_sized_part_without_state_requires_explicit_force(self) -> None:
        job = self.make_job()
        job.target.parent.mkdir(parents=True, exist_ok=True)
        job.part_path.write_bytes(b"x" * len(PAYLOAD))
        with self.assertRaises(sjtudlp.DownloadError):
            job.prepare()
        job.prepare(force=True)
        self.assertEqual(job.bytes_done, 0)
        self.assertEqual(len(job.pending), len(PAYLOAD) // 4096)


if __name__ == "__main__":
    unittest.main()
