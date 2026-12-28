import tempfile
import unittest
from pathlib import Path

from teclosync.public_export_guard import find_unsafe_public_urls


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


if __name__ == "__main__":
    unittest.main()
