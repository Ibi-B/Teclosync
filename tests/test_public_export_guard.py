import tempfile
import unittest
from pathlib import Path

from teclosync.public_export_guard import _urls, find_unsafe_public_urls


class PublicExportGuardTests(unittest.TestCase):
    def _tree(self, playlist):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name) / "iptv"
        release = root / "releases" / "test" / "playlists"
        release.mkdir(parents=True)
        (release / "sample.m3u8").write_text(playlist, encoding="utf-8")
        (root / "catalogue.json").write_text(
            '{"schemaVersion":1,"playlists":[{"path":"releases/test/playlists/sample.m3u8"}]}',
            encoding="utf-8",
        )
        return root

    def test_accepts_safe_stream_and_artwork_urls(self):
        root = self._tree(
            '#EXTM3U\n'
            '#EXTINF:-1 tvg-logo="https://images.example.org/logo.png",News\n'
            'https://cdn.example.org/news/index.m3u8?quality=hd\n'
        )
        self.assertEqual(find_unsafe_public_urls(root), [])

    def test_rejects_credential_bearing_stream_url_without_echoing_it(self):
        secret = "https://provider.example.org/live/private-user/private-pass/123"
        root = self._tree(f"#EXTM3U\n{secret}\n")
        failures = find_unsafe_public_urls(root)
        self.assertEqual(len(failures), 1)
        self.assertIn("unsafe URL", failures[0])
        self.assertNotIn("private-user", failures[0])
        self.assertNotIn("private-pass", failures[0])

    def test_rejects_credential_bearing_artwork_url(self):
        root = self._tree(
            '#EXTM3U\n'
            '#EXTINF:-1 tvg-logo="https://images.example.org/logo.png?X-Amz-Signature=secret",News\n'
            'https://cdn.example.org/news/index.m3u8\n'
        )
        failures = find_unsafe_public_urls(root)
        self.assertEqual(len(failures), 1)
        self.assertIn("unsafe URL", failures[0])

    def test_rejects_unsafe_urls_embedded_in_catalogue_json(self):
        root = self._tree("#EXTM3U\nhttps://cdn.example.org/news/index.m3u8\n")
        (root / "catalogue.json").write_text(
            '{"playlists":[],"diagnostic":"https://host.example.org/live/user/pass/9"}',
            encoding="utf-8",
        )
        failures = find_unsafe_public_urls(root)
        self.assertEqual(len(failures), 1)
        self.assertIn("catalogue.json", failures[0])

    def test_missing_directory_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            failures = find_unsafe_public_urls(Path(directory) / "missing")
        self.assertEqual(len(failures), 1)


class UrlExtractionTests(unittest.TestCase):
    def test_urls_are_extracted_whole_including_the_letter_s(self):
        text = "see https://host.example/live/sassy-user/sassy-pass/99 now"
        self.assertEqual(
            list(_urls(text)),
            ["https://host.example/live/sassy-user/sassy-pass/99"],
        )

    def test_urls_stop_at_whitespace_and_quotes(self):
        text = 'tvg-logo="https://img.example/logo.png" https://cdn.example/a.m3u8 tail'
        self.assertEqual(
            list(_urls(text)),
            ["https://img.example/logo.png", "https://cdn.example/a.m3u8"],
        )

    def test_query_parameters_are_kept_whole(self):
        text = "https://cdn.example/s.m3u8?username=sam&password=sss"
        self.assertEqual(list(_urls(text)), [text])

    def test_rejects_query_credentials_in_a_playlist_line(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "iptv"
            playlists = root / "releases" / "test" / "playlists"
            playlists.mkdir(parents=True)
            (playlists / "sample.m3u8").write_text(
                "#EXTM3U\nhttps://cdn.example/s.m3u8?username=sam&password=sss\n",
                encoding="utf-8",
            )
            (root / "catalogue.json").write_text('{"playlists":[]}', encoding="utf-8")
            failures = find_unsafe_public_urls(root)
        self.assertEqual(len(failures), 1)
        self.assertNotIn("sassy", failures[0])
        self.assertNotIn("sss", failures[0])


if __name__ == "__main__":
    unittest.main()
