import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import zstandard

from teclosync import build, progress
from teclosync.build import build_artifacts, write_m3u
from teclosync.public_export import write_public_catalogue


class FakeDatabase:
    def __init__(self, records, fail_after=None):
        self.records = records
        self.fail_after = fail_after

    def iter_channels(self):
        for index, record in enumerate(self.records):
            if self.fail_after is not None and index >= self.fail_after:
                raise RuntimeError('database_read_failed')
            yield record


def _record(source_id, index, country='se', url=None, logo=''):
    return {
        'channel_key': f'{source_id}-{index}',
        'source_id': source_id,
        'source_run_id': 'run-1',
        'source_record_index': index,
        'name': f'{source_id} {index}',
        'tvg_id': 'x.id' if index % 2 else '',
        'tvg_name': '',
        'tvg_logo': logo,
        'group_title': 'News' if index % 3 == 0 else '',
        'country': country,
        'language': '',
        'stream_url': url or f'https://streams.example.com/{source_id}/{index}.m3u8',
        'original_stream_url': '',
        'stream_type': 'direct',
        'quality': 'unknown',
        'radio': False,
        'provenance': {},
    }


def _ordered(records):
    return sorted(records, key=lambda r: (r['source_id'], r['source_record_index']))


def _read_jsonl_zst(path):
    with open(path, 'rb') as stream:
        data = zstandard.ZstdDecompressor().stream_reader(stream).read()
    return [json.loads(line) for line in data.decode('utf-8').splitlines()]


class StreamingBuildTests(unittest.TestCase):
    def setUp(self):
        self.records = _ordered(
            [_record('alpha', i, 'se') for i in range(1, 8)]
            + [_record('iptv-org-movies', i, 'us') for i in range(1, 6)]
            + [_record('pluto-tv-se', i, 'no') for i in range(1, 4)]
        )

    def test_m3u_slices_match_write_m3u_and_catalogue_round_trips(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = build_artifacts(FakeDatabase(self.records), root / 'dist', 'run-1')
            expected = {
                'live-nordic': [r for r in self.records if r['country'] in {'se', 'no', 'dk', 'fi'}],
                'live-global': self.records,
                'fast-pluto-plex': [r for r in self.records if r['source_id'] == 'pluto-tv-se'],
                'vod-movies-series': [r for r in self.records if r['source_id'] == 'iptv-org-movies'],
            }
            by_id = {artifact['id']: artifact for artifact in manifest['artifacts']}
            for slice_id, rows in expected.items():
                write_m3u(root / f'expected-{slice_id}.m3u8', rows)
                self.assertEqual(
                    (root / 'dist' / f'{slice_id}.m3u8').read_bytes(),
                    (root / f'expected-{slice_id}.m3u8').read_bytes(),
                )
                self.assertEqual(by_id[slice_id]['channel_count'], len(rows))
            self.assertEqual(by_id['tv-catalog']['record_count'], len(self.records))
            self.assertEqual(
                _read_jsonl_zst(root / 'dist' / 'tv-catalog.jsonl.zst'),
                json.loads(json.dumps(self.records)),
            )

    def test_empty_slices_create_no_file_and_empty_database_fails_cleanly(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            build_artifacts(FakeDatabase([_record('alpha', 1, 'us')]), root / 'dist', 'run-1')
            self.assertFalse((root / 'dist' / 'live-nordic.m3u8').exists())
            self.assertFalse((root / 'dist' / 'fast-pluto-plex.m3u8').exists())
            with self.assertRaises(build.BuildError):
                build_artifacts(FakeDatabase([]), root / 'empty', 'run-1')
            self.assertEqual(list((root / 'empty').iterdir()), [])

    def test_zstandard_uses_level_6_with_all_threads(self):
        real = zstandard.ZstdCompressor
        with tempfile.TemporaryDirectory() as directory:
            with mock.patch.object(build.zstandard, 'ZstdCompressor', side_effect=real) as compressor:
                build_artifacts(FakeDatabase(self.records), Path(directory) / 'dist', 'run-1')
        compressor.assert_called_once_with(level=6, threads=-1)

    def test_writers_are_closed_when_the_pass_fails_midway(self):
        real_m3u_close = build.LazyM3UWriter.close
        real_jsonl_close = build.JsonlZstWriter.close
        with tempfile.TemporaryDirectory() as directory:
            with mock.patch.object(
                build.LazyM3UWriter, 'close', autospec=True, side_effect=real_m3u_close,
            ) as m3u_close, mock.patch.object(
                build.JsonlZstWriter, 'close', autospec=True, side_effect=real_jsonl_close,
            ) as jsonl_close:
                with self.assertRaisesRegex(RuntimeError, 'database_read_failed'):
                    build_artifacts(
                        FakeDatabase(self.records, fail_after=5),
                        Path(directory) / 'dist',
                        'run-1',
                    )
            self.assertEqual(m3u_close.call_count, 4)
            self.assertEqual(jsonl_close.call_count, 1)
            self.assertEqual(len(_read_jsonl_zst(Path(directory) / 'dist' / 'tv-catalog.jsonl.zst')), 5)

    def test_one_failing_close_does_not_leave_other_writers_open(self):
        real_m3u_close = build.LazyM3UWriter.close
        real_jsonl_close = build.JsonlZstWriter.close
        failed_once = False

        def close_then_fail_once(writer):
            nonlocal failed_once
            real_m3u_close(writer)
            if not failed_once:
                failed_once = True
                raise OSError('disk_full')

        with tempfile.TemporaryDirectory() as directory:
            with mock.patch.object(
                build.LazyM3UWriter, 'close', autospec=True, side_effect=close_then_fail_once,
            ), mock.patch.object(
                build.JsonlZstWriter, 'close', autospec=True, side_effect=real_jsonl_close,
            ) as jsonl_close:
                with self.assertRaises(OSError):
                    build_artifacts(FakeDatabase(self.records), Path(directory) / 'dist', 'run-1')
            self.assertEqual(jsonl_close.call_count, 1)

    def test_build_stats_log_is_counts_only(self):
        captured = io.StringIO()
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stderr(captured):
            build_artifacts(FakeDatabase(self.records), Path(directory) / 'dist', 'run-1')
        output = captured.getvalue()
        self.assertIn('build_stats', output)
        self.assertIn('zstd_level=6', output)
        self.assertNotIn('https://', output)
        self.assertNotIn('streams.example.com', output)

    def test_peak_rss_mb_is_a_positive_number_or_none(self):
        value = progress.peak_rss_mb()
        self.assertTrue(value is None or value > 0)


class StreamingPublicExportTests(unittest.TestCase):
    def sources(self):
        return [
            {'id': 'zeta', 'name': 'Zeta', 'category': 'live_tv', 'region': 'se'},
            {'id': 'alpha', 'name': 'Alpha', 'category': 'live_tv', 'region': 'se'},
        ]

    def records(self):
        return _ordered(
            [_record('alpha', i) for i in range(1, 5)]
            + [_record('alpha', 9, url='http://192.168.1.8/x.m3u8')]
            + [_record('zeta', i) for i in range(1, 4)]
            + [_record('zeta', 9, url='https://streams.example.com/live?token=secret')]
        )

    def test_streamed_playlists_match_filtered_rows_in_source_order(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            catalogue = write_public_catalogue(
                FakeDatabase(self.records()), self.sources(), [], root / 'pub', 'run-1',
            )
            self.assertEqual([p['id'] for p in catalogue['playlists']], ['zeta', 'alpha'])
            self.assertEqual([p['channelCount'] for p in catalogue['playlists']], [3, 4])
            self.assertEqual(catalogue['channelCount'], 7)
            for playlist in catalogue['playlists']:
                text = (root / 'pub' / playlist['path']).read_text(encoding='utf-8')
                self.assertEqual(text.count('#EXTM3U'), 1)
                self.assertNotIn('192.168.1.8', text)
                self.assertNotIn('secret', text)

    def test_unsorted_input_still_gives_one_header_per_playlist(self):
        rows = self.records()
        mixed = rows[::2] + rows[1::2]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            catalogue = write_public_catalogue(
                FakeDatabase(mixed), self.sources(), [], root / 'pub', 'run-1',
            )
            self.assertEqual([p['channelCount'] for p in catalogue['playlists']], [3, 4])
            for playlist in catalogue['playlists']:
                text = (root / 'pub' / playlist['path']).read_text(encoding='utf-8')
                self.assertEqual(text.count('#EXTM3U'), 1)

    def test_writers_are_closed_when_the_pass_fails_midway(self):
        real_close = build.LazyM3UWriter.close
        with tempfile.TemporaryDirectory() as directory:
            with mock.patch.object(
                build.LazyM3UWriter, 'close', autospec=True, side_effect=real_close,
            ) as close:
                with self.assertRaisesRegex(RuntimeError, 'database_read_failed'):
                    write_public_catalogue(
                        FakeDatabase(self.records(), fail_after=6),
                        self.sources(),
                        [],
                        Path(directory) / 'pub',
                        'run-1',
                    )
            self.assertGreaterEqual(close.call_count, 2)

    def test_stats_log_is_counts_only(self):
        captured = io.StringIO()
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stderr(captured):
            write_public_catalogue(
                FakeDatabase(self.records()), self.sources(), [], Path(directory) / 'pub', 'run-1',
            )
        output = captured.getvalue()
        self.assertIn('public_export_stats', output)
        self.assertNotIn('https://', output)


if __name__ == '__main__':
    unittest.main()
