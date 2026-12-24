import asyncio
import io
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import MagicMock, patch

from teclosync import progress
from teclosync.parsers.m3u import malformed_total, parse_m3u
from teclosync.refresh import refresh_source
from teclosync.staging import StagingDatabase


def parse(text):
    stats = {}
    entries = list(parse_m3u(text.splitlines(), 'test-source', stats))
    return entries, stats


def feed(good, orphan_urls=0, broken_extinf=0):
    lines = ['#EXTM3U']
    for index in range(good):
        lines += [f'#EXTINF:-1,Good {index}', f'https://example.org/good-{index}']
    for index in range(orphan_urls):
        lines.append(f'https://example.org/orphan-{index}')
    for index in range(broken_extinf):
        lines.append(f'#EXTINF:-1,Broken {index}')
    return '\n'.join(lines) + '\n'


class RecoveryParserTests(unittest.TestCase):
    def test_clean_playlist_has_no_malformed_entries(self):
        entries, stats = parse('#EXTM3U\n#EXTINF:-1,A\nhttps://example.org/a\n')
        self.assertEqual(len(entries), 1)
        self.assertEqual(malformed_total(stats), 0)

    def test_consecutive_extinf_keeps_the_later_entry(self):
        entries, stats = parse(
            '#EXTM3U\n#EXTINF:-1,Broken\n#EXTINF:-1,Good\nhttps://example.org/good\n'
        )
        self.assertEqual(
            [(e.name, e.url) for e in entries],
            [('Good', 'https://example.org/good')],
        )
        self.assertEqual(stats['extinf_without_url'], 1)

    def test_orphan_url_at_start(self):
        entries, stats = parse(
            'https://example.org/orphan\n#EXTINF:-1,A\nhttps://example.org/a\n'
        )
        self.assertEqual([(e.name, e.url) for e in entries], [('A', 'https://example.org/a')])
        self.assertEqual(stats['url_without_extinf'], 1)

    def test_orphan_url_in_middle_preserves_order_and_pairing(self):
        entries, stats = parse(
            '#EXTINF:-1,A\nhttps://example.org/a\n'
            'https://example.org/orphan\n'
            '#EXTINF:-1,B\nhttps://example.org/b\n'
        )
        self.assertEqual(
            [(e.name, e.url, e.source_record_index) for e in entries],
            [('A', 'https://example.org/a', 1), ('B', 'https://example.org/b', 2)],
        )
        self.assertEqual(stats['url_without_extinf'], 1)

    def test_trailing_extinf_is_discarded(self):
        entries, stats = parse('#EXTINF:-1,A\nhttps://example.org/a\n#EXTINF:-1,Tail\n')
        self.assertEqual([e.name for e in entries], ['A'])
        self.assertEqual(stats['extinf_without_url'], 1)

    def test_malformed_at_start_middle_and_end(self):
        entries, stats = parse(
            'https://example.org/orphan-start\n'
            '#EXTINF:-1,A\nhttps://example.org/a\n'
            '#EXTINF:-1,Broken\n'
            '#EXTINF:-1,B\nhttps://example.org/b\n'
            'https://example.org/orphan-middle\n'
            '#EXTINF:-1,C\nhttps://example.org/c\n'
            '#EXTINF:-1,Tail\n'
        )
        self.assertEqual(
            [(e.name, e.url) for e in entries],
            [
                ('A', 'https://example.org/a'),
                ('B', 'https://example.org/b'),
                ('C', 'https://example.org/c'),
            ],
        )
        self.assertEqual(stats['parsed_entries'], 3)
        self.assertEqual(stats['extinf_without_url'], 2)
        self.assertEqual(stats['url_without_extinf'], 2)
        self.assertEqual(malformed_total(stats), 4)

    def test_works_without_stats_argument(self):
        self.assertEqual(len(list(parse_m3u(['https://example.org/x'], 'test-source'))), 0)


class RecoveryRefreshTests(unittest.TestCase):
    def run_source(self, text, min_records=1):
        source = {
            'id': 'test-source',
            'name': 'Test',
            'category': 'live_tv',
            'format': 'm3u',
            'url': 'https://example.org/feed.m3u',
            'min_records': min_records,
            'timeout_seconds': 5,
        }
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        database = StagingDatabase(Path(directory.name) / 'state.db')
        database.register_source(source)
        database.begin_source_run('test-source', 'run-1', '2026-01-01T00:00:00Z')

        async def fake_fetch(session, source):
            return text

        with patch('teclosync.refresh.fetch_text', side_effect=fake_fetch):
            result = asyncio.run(
                refresh_source(MagicMock(), database, source, 'run-1', 'started')
            )
        return database, result

    def test_feed_with_few_malformed_entries_stays_healthy(self):
        database, result = self.run_source(feed(19, orphan_urls=1))
        self.assertEqual(result['status'], 'healthy')
        self.assertEqual(result['record_count'], 19)
        self.assertEqual(result['malformed_entry_count'], 1)
        self.assertEqual(database.source_channel_count('test-source'), 19)

    def test_feed_at_the_ratio_limit_stays_healthy(self):
        _, result = self.run_source(feed(9, broken_extinf=1))
        self.assertEqual(result['status'], 'healthy')
        self.assertEqual(result['malformed_entry_count'], 1)

    def test_feed_above_the_ratio_limit_fails(self):
        database, result = self.run_source(feed(9, orphan_urls=2))
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['reason'], 'm3u_malformed_ratio_exceeded')
        self.assertEqual(result['malformed_entry_count'], 2)
        self.assertIn('parsed=9', result['reason_detail'])
        self.assertIn('url_without_extinf=2', result['reason_detail'])
        self.assertEqual(database.source_channel_count('test-source'), 0)

    def test_feed_without_any_valid_entry_fails(self):
        _, result = self.run_source(feed(0, broken_extinf=2))
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['reason'], 'm3u_no_valid_entries')
        self.assertEqual(result['malformed_entry_count'], 2)

    def test_min_records_is_still_enforced(self):
        _, result = self.run_source(feed(1), min_records=2)
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['reason'], 'record_count_1_below_minimum_2')


class MalformedLogTests(unittest.TestCase):
    def capture(self, result):
        buffer = io.StringIO()
        with redirect_stderr(buffer):
            progress.log_source(result, 1.0)
        return buffer.getvalue()

    def test_failed_line_has_reason_code_and_malformed_count(self):
        out = self.capture({
            'source_id': 'test-source',
            'status': 'failed',
            'reason': 'm3u_malformed_ratio_exceeded',
            'record_count': 0,
            'malformed_entry_count': 2,
        })
        self.assertIn('reason=m3u_malformed_ratio_exceeded', out)
        self.assertIn('malformed_entries=2', out)

    def test_clean_line_has_no_malformed_field(self):
        out = self.capture({
            'source_id': 'test-source',
            'status': 'healthy',
            'record_count': 5,
        })
        self.assertNotIn('malformed_entries', out)


if __name__ == '__main__':
    unittest.main()
