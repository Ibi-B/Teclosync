import asyncio
import io
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from teclosync import progress
from teclosync.refresh import refresh_sources
from teclosync.staging import StagingDatabase

M3U = '#EXTM3U\n#EXTINF:-1,Test\nhttps://example.org/stream\n'


def capture(func):
    buffer = io.StringIO()
    with redirect_stderr(buffer):
        func()
    return buffer.getvalue()


class LogTests(unittest.TestCase):
    def test_log_formats_fields_and_skips_none(self):
        out = capture(lambda: progress.log('x', a=1, b=2.345, c=True, d=None, e='ok'))
        self.assertEqual(out.strip(), '[teclosync] x a=1 b=2.3 c=true e=ok')

    def test_log_replaces_url_characters(self):
        out = capture(lambda: progress.log('x', note='https://host.example/path?token=abc'))
        self.assertNotIn('/', out)
        self.assertNotIn('?', out)
        self.assertNotIn('=abc', out)

    def test_safe_token_keeps_only_reason_code(self):
        self.assertEqual(progress.safe_token('ValueError: bad https://host.example/x'), 'ValueError')
        self.assertEqual(progress.safe_token('http_404'), 'http_404')
        self.assertEqual(progress.safe_token(''), 'unknown')

    def test_log_source_failed_has_reason_code_only(self):
        result = {
            'source_id': 'health-abc',
            'status': 'failed',
            'reason': 'ValueError: https://host.example/secret',
            'record_count': 0,
            'source_record_count': 3,
        }
        out = capture(lambda: progress.log_source(result, 1.25))
        self.assertIn('source_id=health-abc', out)
        self.assertIn('status=failed', out)
        self.assertIn('elapsed_s=1.2', out.replace('1.3', '1.2'))
        self.assertIn('reason=ValueError', out)
        self.assertNotIn('host.example', out)
        self.assertNotIn('secret', out)

    def test_phase_logs_start_and_end(self):
        def run():
            with progress.phase('refresh', sources=4):
                pass

        out = capture(run)
        self.assertIn('phase name=refresh state=start sources=4', out)
        self.assertIn('phase name=refresh state=end elapsed_s=', out)

    def test_phase_logs_error_and_reraises(self):
        def run():
            with self.assertRaises(RuntimeError):
                with progress.phase('build'):
                    raise RuntimeError('boom https://host.example/x')

        out = capture(run)
        self.assertIn('phase name=build state=error', out)
        self.assertIn('error=RuntimeError', out)
        self.assertNotIn('boom', out)
        self.assertNotIn('host.example', out)


class RefreshProgressTests(unittest.TestCase):
    def source(self):
        return {
            'id': 'test-source',
            'name': 'Test',
            'category': 'live_tv',
            'format': 'm3u',
            'url': 'https://example.org/feed.m3u',
            'min_records': 1,
            'timeout_seconds': 5,
        }

    def run_refresh(self, fetch, **kwargs):
        temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(temporary_directory.cleanup)
        database = StagingDatabase(Path(temporary_directory.name) / 'state.db')
        source = self.source()
        database.register_source(source)
        database.begin_source_run(source['id'], 'run-1', '2026-01-01T00:00:00Z')
        buffer = io.StringIO()
        with patch('teclosync.refresh.fetch_text', side_effect=fetch):
            with redirect_stderr(buffer):
                asyncio.run(refresh_sources(database, [source], run_id='run-1', **kwargs))
        return buffer.getvalue()

    def test_per_source_line_has_counts_and_no_urls(self):
        async def fetch(session, source):
            return M3U

        out = self.run_refresh(fetch)
        self.assertIn('source source_id=test-source status=healthy', out)
        self.assertIn('records=1', out)
        self.assertIn('refresh_start total=1', out)
        self.assertIn('refresh_end done=1 total=1 failed=0', out)
        self.assertNotIn('example.org', out)

    def test_heartbeat_reports_in_flight_source(self):
        async def fetch(session, source):
            await asyncio.sleep(0.35)
            return M3U

        out = self.run_refresh(fetch, heartbeat_seconds=0.1)
        self.assertIn('heartbeat done=0 total=1 failed=0', out)
        self.assertIn('in_flight=test-source:', out)
        self.assertNotIn('example.org', out)

    def test_heartbeat_can_be_disabled(self):
        async def fetch(session, source):
            await asyncio.sleep(0.2)
            return M3U

        out = self.run_refresh(fetch, heartbeat_seconds=0)
        self.assertNotIn('heartbeat', out)


if __name__ == '__main__':
    unittest.main()
