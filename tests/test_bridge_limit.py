import os
import unittest
from unittest.mock import patch

from teclosync.__main__ import add_health_sources
from teclosync.health.bridge import MAX_SOURCES, resolve_limit

ENV = 'TECLOSYNC_HEALTH_BRIDGE_LIMIT'
STATS = {'active': 0, 'eligible': 0, 'skippedUnsafe': 0, 'skippedOverLimit': 0}


class ResolveLimitTests(unittest.TestCase):
    def test_unset_and_empty_mean_no_limit(self):
        for value in (None, '', '   ', '\n'):
            self.assertEqual(resolve_limit(value), MAX_SOURCES)

    def test_whitespace_is_stripped_before_parsing(self):
        self.assertEqual(resolve_limit(' 10 '), 10)
        self.assertEqual(resolve_limit('\t5\n'), 5)

    def test_invalid_or_non_positive_means_no_limit(self):
        for value in ('abc', '10.5', '-3', '0', '1e3', '10 20'):
            self.assertEqual(resolve_limit(value), MAX_SOURCES, value)

    def test_large_values_are_capped(self):
        self.assertEqual(resolve_limit(str(MAX_SOURCES + 500)), MAX_SOURCES)

    def test_limit_of_one(self):
        self.assertEqual(resolve_limit('1'), 1)


class AddHealthSourcesLimitTests(unittest.TestCase):
    def call(self, value):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(ENV, None)
            if value is not None:
                os.environ[ENV] = value
            with patch('teclosync.health.r2.HealthStore'), patch(
                'teclosync.health.bridge.load_health_sources',
                return_value=([], dict(STATS)),
            ) as loader:
                _, info = add_health_sources([])
        return loader, info

    def test_unset_passes_default_limit(self):
        loader, info = self.call(None)
        self.assertEqual(loader.call_args.kwargs['limit'], MAX_SOURCES)
        self.assertEqual(info['limit'], MAX_SOURCES)

    def test_empty_passes_default_limit(self):
        loader, _ = self.call('')
        self.assertEqual(loader.call_args.kwargs['limit'], MAX_SOURCES)

    def test_padded_value_is_parsed(self):
        loader, info = self.call(' 10 ')
        self.assertEqual(loader.call_args.kwargs['limit'], 10)
        self.assertEqual(info['limit'], 10)


if __name__ == '__main__':
    unittest.main()
