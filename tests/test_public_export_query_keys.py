import unittest

from teclosync.public_export import (
    _PUBLIC_STREAM_SCHEMES,
    _is_public_stream,
    _is_redistributable_url,
    _sanitize_public_record,
)

BASE = 'http://cdn.provider.net/stream/1.m3u8'
NEW_KEYS = ('username', 'user', 'usr', 'login', 'pass', 'pwd', 'pw')


def ok(url):
    return _is_redistributable_url(url, _PUBLIC_STREAM_SCHEMES)


class CredentialQueryKeyTests(unittest.TestCase):
    def test_baseline_url_is_public(self):
        self.assertTrue(ok(BASE))
        self.assertTrue(ok(BASE + '?quality=hd&lang=sv'))

    def test_new_credential_keys_are_blocked(self):
        for key in NEW_KEYS:
            self.assertFalse(ok(f'{BASE}?{key}=abc'), key)
            self.assertFalse(ok(f'{BASE}?quality=hd&{key}='), key)

    def test_key_spelling_variants_are_blocked(self):
        for key in ('User_Name', 'USER', 'user-name', 'Login', 'PWD'):
            self.assertFalse(ok(f'{BASE}?{key}=abc'), key)

    def test_existing_keys_still_blocked(self):
        for key in ('password', 'token', 'apikey'):
            self.assertFalse(ok(f'{BASE}?{key}=abc'), key)

    def test_stream_url_with_credentials_is_not_public(self):
        self.assertFalse(_is_public_stream({'stream_url': f'{BASE}?username=u&type=m3u'}))
        self.assertTrue(_is_public_stream({'stream_url': BASE}))

    def test_logo_with_credentials_is_blanked_but_row_kept(self):
        row = {'stream_url': BASE, 'tvg_logo': 'https://img.provider.net/l.png?user=u'}
        safe = _sanitize_public_record(row)
        self.assertEqual((safe['stream_url'], safe['tvg_logo']), (BASE, ''))
        clean = {'stream_url': BASE, 'tvg_logo': 'https://img.provider.net/l.png'}
        self.assertEqual(_sanitize_public_record(clean)['tvg_logo'], clean['tvg_logo'])


if __name__ == '__main__':
    unittest.main()
