import gzip
import io
import json
import tempfile
import unittest
from pathlib import Path

from teclosync import private_publish
from teclosync.private_export import GzipM3UWriter, write_private_catalogue
from teclosync.staging import StagingDatabase

RUN_ID = '20261224T210816Z'
CREDENTIAL_URL = 'http://user:pass@host.example/live/user/pass/1.ts?token=abc'


def record(source_id, index, url=None):
    return {
        'source_id': source_id,
        'tvg_id': '',
        'tvg_name': '',
        'tvg_logo': '',
        'group_title': 'Group',
        'name': f'{source_id} {index}',
        'stream_url': url or f'https://host.example/{source_id}/{index}.m3u8',
    }


class FakeDatabase:
    def __init__(self, rows):
        self.rows = rows

    def iter_channels(self):
        return iter(self.rows)


class FakeS3:
    def __init__(self):
        self.objects = {}
        self.events = []
        self.gets = []

    def upload_file(self, path, bucket, key, ExtraArgs=None):
        self.objects[key] = (Path(path).read_bytes(), ExtraArgs or {})
        self.events.append(('upload', key))

    def head_object(self, Bucket, Key):
        data, extra = self.objects[Key]
        return {'ContentLength': len(data), 'Metadata': extra.get('Metadata', {})}

    def put_object(self, Bucket, Key, Body, **kwargs):
        self.objects[Key] = (Body, kwargs)
        self.events.append(('put', Key))

    def get_object(self, Bucket, Key):
        self.gets.append(Key)
        return {'Body': io.BytesIO(self.objects[Key][0])}

    def get_paginator(self, name):
        store = self

        class Paginator:
            def paginate(self, Bucket, Prefix, Delimiter=None):
                keys = [key for key in store.objects if key.startswith(Prefix)]
                if Delimiter:
                    prefixes = sorted({
                        Prefix + key[len(Prefix):].split('/')[0] + '/'
                        for key in keys if '/' in key[len(Prefix):]
                    })
                    return [{'CommonPrefixes': [{'Prefix': item} for item in prefixes]}]
                return [{'Contents': [{'Key': key} for key in keys]}]

        return Paginator()

    def delete_objects(self, Bucket, Delete):
        for item in Delete['Objects']:
            self.objects.pop(item['Key'], None)
        return {}


class RetainedSourceTests(unittest.TestCase):
    def test_database_lists_all_sources_that_still_have_channels(self):
        with tempfile.TemporaryDirectory() as directory:
            database = StagingDatabase(Path(directory) / 'catalogue.db')
            source = {
                'id': 'health-0123456789abcdef',
                'name': 'Retained health list',
                'category': 'community',
                'format': 'm3u',
                'url': 'https://example.test/list.m3u',
                'min_records': 1,
                'timeout_seconds': 60,
            }
            database.register_source(source)
            database.begin_source_run(source['id'], RUN_ID, '2026-12-24T00:00:00Z')
            database.replace_source_channels(source['id'], RUN_ID, [{
                'channel_key': 'one',
                'source_id': source['id'],
                'source_run_id': RUN_ID,
                'source_record_index': 0,
                'name': 'Retained channel',
                'tvg_id': '',
                'tvg_name': '',
                'tvg_logo': '',
                'group_title': 'News',
                'country': '',
                'language': '',
                'stream_url': CREDENTIAL_URL,
                'original_stream_url': CREDENTIAL_URL,
                'stream_type': 'unknown',
                'quality': 'unknown',
                'radio': False,
                'provenance': {},
            }])
            retained = list(database.iter_sources_with_channels())
        self.assertEqual(len(retained), 1)
        self.assertEqual(retained[0]['id'], source['id'])
        self.assertEqual(retained[0]['name'], source['name'])


class PrivateExportTests(unittest.TestCase):
    def export(self, directory, rows=None, sources=None):
        rows = rows if rows is not None else [
            record('a-src', 1, CREDENTIAL_URL),
            record('a-src', 2),
            record('b-src', 1),
        ]
        sources = sources if sources is not None else [
            {'id': 'a-src', 'name': 'A', 'category': 'community'},
            {'id': 'b-src', 'name': 'B', 'category': 'fast_tv'},
            {'id': 'c-src', 'name': 'C'},
        ]
        return write_private_catalogue(FakeDatabase(rows), sources, [], directory, RUN_ID)

    def test_playlists_are_gzip_and_keep_every_url(self):
        with tempfile.TemporaryDirectory() as directory:
            catalogue = self.export(directory)
            path = Path(directory) / catalogue['playlists'][0]['path']
            text = gzip.decompress(path.read_bytes()).decode('utf-8')
        self.assertTrue(text.startswith('#EXTM3U\n'))
        self.assertIn(CREDENTIAL_URL, text)
        self.assertEqual(text.count('#EXTINF'), 2)

    def test_catalogue_lists_only_sources_with_channels(self):
        with tempfile.TemporaryDirectory() as directory:
            catalogue = self.export(directory)
            written = json.loads(
                (Path(directory) / 'releases' / RUN_ID / 'catalogue.json').read_text(encoding='utf-8')
            )
        self.assertEqual([p['id'] for p in catalogue['playlists']], ['a-src', 'b-src'])
        self.assertEqual(catalogue['channelCount'], 3)
        self.assertEqual(written['visibility'], 'private')
        self.assertEqual(written['playlists'][0]['encoding'], 'gzip')

    def test_invalid_run_id_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ValueError):
                write_private_catalogue(FakeDatabase([]), [], [], directory, '../x')

    def test_no_channels_raises(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ValueError):
                self.export(directory, rows=[])

    def test_writer_reopen_appends_one_header(self):
        with tempfile.TemporaryDirectory() as directory:
            writer = GzipM3UWriter(Path(directory) / 'x.m3u8')
            writer.write(record('s', 1))
            writer.close()
            writer.write(record('s', 2))
            writer.close()
            text = gzip.decompress((Path(directory) / 'x.m3u8').read_bytes()).decode('utf-8')
        self.assertEqual(text.count('#EXTM3U'), 1)
        self.assertEqual(text.count('#EXTINF'), 2)


class PrivatePublishTests(unittest.TestCase):
    def publish(self, client, directory, keep=private_publish.KEEP_RELEASES):
        catalogue = PrivateExportTests().export(directory)
        stats = private_publish.publish_private_release(
            client, 'bucket', 'private', catalogue, directory, keep=keep,
        )
        return catalogue, stats

    def test_upload_sets_gzip_headers_and_writes_pointer_last(self):
        client = FakeS3()
        with tempfile.TemporaryDirectory() as directory:
            _, stats = self.publish(client, directory)
        playlist = client.objects[f'private/releases/{RUN_ID}/playlists/a-src.m3u8'][1]
        self.assertEqual(playlist['ContentEncoding'], 'gzip')
        self.assertEqual(playlist['ContentType'], 'audio/x-mpegurl')
        self.assertEqual(stats['files'], 3)
        self.assertEqual(client.events[-1], ('put', 'private/current.json'))
        pointer = json.loads(client.objects['private/current.json'][0])
        self.assertEqual(pointer['run_id'], RUN_ID)
        self.assertEqual(pointer['catalogue_key'], f'private/releases/{RUN_ID}/catalogue.json')

    def test_no_playlist_is_downloaded_back(self):
        client = FakeS3()
        with tempfile.TemporaryDirectory() as directory:
            self.publish(client, directory)
        self.assertEqual(client.gets, ['private/current.json'])

    def test_prune_keeps_only_current_private_release(self):
        client = FakeS3()
        for old in ('20261224T000001Z', '20261224T000002Z', '20261224T000003Z'):
            client.objects[f'private/releases/{old}/catalogue.json'] = (b'1', {})
        client.objects['telclosync/state/releases/keep/teclo-sync.db'] = (b'1', {})
        with tempfile.TemporaryDirectory() as directory:
            _, stats = self.publish(client, directory)
        remaining = {
            key.split('/')[2] for key in client.objects if key.startswith('private/releases/')
        }
        self.assertEqual(len(remaining), 1)
        self.assertIn(RUN_ID, remaining)
        self.assertNotIn('20261224T000001Z', remaining)
        self.assertNotIn('20261224T000002Z', remaining)
        self.assertNotIn('20261224T000003Z', remaining)
        self.assertEqual(stats['pruned_releases'], 1)
        self.assertIn('telclosync/state/releases/keep/teclo-sync.db', client.objects)

    def test_prefix_validation(self):
        self.assertEqual(private_publish.resolve_prefix(None, 'telclosync/state'), 'private')
        self.assertEqual(private_publish.resolve_prefix('priv/app', 'telclosync/state'), 'priv/app')
        for bad in ('telclosync/state', 'telclosync', 'telclosync/state/x', '../x', 'Bad Prefix'):
            with self.assertRaises(private_publish.PrivatePublishError):
                private_publish.resolve_prefix(bad, 'telclosync/state')


if __name__ == '__main__':
    unittest.main()
