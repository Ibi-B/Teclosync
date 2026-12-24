import os
import unittest
from unittest.mock import patch

from teclosync.__main__ import load_bridge_candidates
from teclosync.health.bridge import DEFAULT_BATCH, MAX_SOURCES, resolve_limit

ENV = 'TECLOSYNC_HEALTH_BRIDGE_LIMIT'
CRED_ENV = 'TECLOSYNC_ALLOW_CREDENTIAL_SOURCES'
STATS = {'active': 0, 'eligible': 0, 'skippedUnsafe': 0}


class ResolveLimitTests(unittest.TestCase):
    def test_default_batch_is_ten(self):
        self.assertEqual(DEFAULT_BATCH, 10)

    def test_unset_and_empty_use_the_default_batch(self):
        for value in (None, '', '   '):
            self.assertEqual(resolve_limit(value), DEFAULT_BATCH)

    def test_whitespace_is_stripped_before_parsing(self):
        self.assertEqual(resolve_limit(' 25 '), 25)
        self.assertEqual(resolve_limit(' 5 '), 5)

    def test_invalid_or_non_positive_use_the_default_batch(self):
        for value in ('abc', '10.5', '-3', '0', '1e3', '10 20'):
            self.assertEqual(resolve_limit(value), DEFAULT_BATCH, value)

    def test_large_values_are_capped(self):
        self.assertEqual(resolve_limit(str(MAX_SOURCES + 500)), MAX_SOURCES)

    def test_limit_of_one(self):
        self.assertEqual(resolve_limit('1'), 1)


class LoadBridgeCandidatesTests(unittest.TestCase):
    def call(self, limit=None, credentials=None):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(ENV, None)
            os.environ.pop(CRED_ENV, None)
            if limit is not None:
                os.environ[ENV] = limit
            if credentials is not None:
                os.environ[CRED_ENV] = credentials
            with patch('teclosync.health.r2.HealthStore'), patch(
                'teclosync.health.bridge.load_eligible_sources',
                return_value=([], dict(STATS)),
            ) as loader:
                _, size, info = load_bridge_candidates()
        return loader, size, info

    def test_unset_uses_the_default_batch(self):
        _, size, info = self.call()
        self.assertEqual((size, info['limit']), (DEFAULT_BATCH, DEFAULT_BATCH))

    def test_padded_value_is_parsed(self):
        _, size, info = self.call(limit=' 25 ')
        self.assertEqual((size, info['limit']), (25, 25))

    def test_credential_urls_are_off_by_default(self):
        loader, _, info = self.call()
        self.assertIs(loader.call_args.kwargs['allow_userinfo'], False)
        self.assertEqual(info['allowCredentials'], 0)

    def test_credential_urls_need_the_exact_value_one(self):
        loader, _, info = self.call(credentials='1')
        self.assertIs(loader.call_args.kwargs['allow_userinfo'], True)
        self.assertEqual(info['allowCredentials'], 1)
        for value in ('true', 'yes', '0', ''):
            loader, _, info = self.call(credentials=value)
            self.assertIs(loader.call_args.kwargs['allow_userinfo'], False, value)

    def test_loader_failure_is_reported_as_a_type_name_only(self):
        with patch('teclosync.health.r2.HealthStore') as store:
            store.from_env.side_effect = KeyError('secret-name')
            candidates, size, info = load_bridge_candidates()
        self.assertEqual((candidates, size, info['error']), ([], 0, 'KeyError'))
        self.assertNotIn('secret', str(info))


if __name__ == '__main__':
    unittest.main()
