import unittest

from teclosync.svt_resolver import (
    SVT_CHANNELS,
    render_svt_m3u,
    resolver_uri,
    validate_resolver_uri,
)


class SvtResolverDescriptorTests(unittest.TestCase):
    def test_exact_five_channel_allowlist(self):
        expected = {
            "ch-svt1", "ch-svt2", "ch-svt24",
            "ch-barnkanalen", "ch-kunskapskanalen",
        }
        self.assertEqual({row["channel_id"] for row in SVT_CHANNELS}, expected)
        for channel_id in expected:
            self.assertTrue(validate_resolver_uri(resolver_uri(channel_id)))
        for rejected in (
            "beasted-resolve://svt-play/ch-svt1/extra",
            "beasted-resolve://other/ch-svt1",
            "beasted-resolve://svt-play/ch-unknown",
            "beasted-resolve://svt-play/ch-svt1?token=x",
            "beasted-resolve://svt-play@evil/ch-svt1",
            "http://svt-play/ch-svt1",
        ):
            self.assertFalse(validate_resolver_uri(rejected), rejected)

    def test_m3u_metadata_is_consistent_and_fixture_only(self):
        output = render_svt_m3u()
        self.assertEqual(output.count("#EXTINF:"), 5)
        self.assertEqual(output.count("x-provider=\"svt-play\""), 5)
        self.assertEqual(output.count("x-resolver=\"svt-play\""), 5)
        for channel in SVT_CHANNELS:
            self.assertIn(f'tvg-id="{channel["tvg_id"]}"', output)
            self.assertIn(resolver_uri(channel["channel_id"]), output)
        self.assertNotIn("akamaized.net", output)
        self.assertNotIn("svt-live-channel", output)


if __name__ == "__main__":
    unittest.main()
