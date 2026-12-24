import asyncio
import unittest
from unittest.mock import patch

import aiohttp

from teclosync import refresh
from teclosync.refresh import SourceRefreshError, fetch_text


class FakeResponse:
    def __init__(self, status=200, body='#EXTM3U\n'):
        self.status = status
        self.body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def text(self, errors=None):
        return self.body


class FakeSession:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append(kwargs)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class FakeServerTimeout(aiohttp.ClientError, asyncio.TimeoutError):
    pass


def _source(timeout_seconds=60):
    return {
        'id': 'test-source',
        'url': 'https://example.org/feed.m3u',
        'timeout_seconds': timeout_seconds,
    }


class FetchTextTests(unittest.TestCase):
    def fetch(self, outcomes, source=None, clock=None):
        session = FakeSession(outcomes)
        sleeps = []

        async def fake_sleep(seconds):
            sleeps.append(seconds)
            if clock is not None:
                clock[0] += clock_step[0]

        clock_step = [0]
        self.clock_step = clock_step
        patches = [patch('teclosync.refresh.asyncio.sleep', side_effect=fake_sleep)]
        if clock is not None:
            patches.append(patch('teclosync.refresh._now', side_effect=lambda: clock[0]))
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        return session, sleeps

    def run_fetch(self, session, source=None):
        return asyncio.run(fetch_text(session, source or _source()))

    def test_timeout_is_not_retried(self):
        session, sleeps = self.fetch([asyncio.TimeoutError()])
        with self.assertRaises(SourceRefreshError) as caught:
            self.run_fetch(session)
        self.assertEqual(caught.exception.reason, 'TimeoutError')
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(sleeps, [])

    def test_aiohttp_server_timeout_is_not_retried(self):
        session, sleeps = self.fetch([FakeServerTimeout()])
        with self.assertRaises(SourceRefreshError) as caught:
            self.run_fetch(session)
        self.assertEqual(caught.exception.reason, 'TimeoutError')
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(sleeps, [])

    def test_connection_errors_are_still_retried_with_backoff(self):
        session, sleeps = self.fetch([aiohttp.ClientConnectionError()] * 3)
        with self.assertRaises(SourceRefreshError) as caught:
            self.run_fetch(session)
        self.assertEqual(caught.exception.reason, 'ClientConnectionError')
        self.assertEqual(len(session.calls), 3)
        self.assertEqual(sleeps, [1, 2])

    def test_retryable_status_then_success(self):
        session, sleeps = self.fetch([FakeResponse(503), FakeResponse(200, 'playlist')])
        self.assertEqual(self.run_fetch(session), 'playlist')
        self.assertEqual(len(session.calls), 2)
        self.assertEqual(sleeps, [1])

    def test_persistent_retryable_status_reports_http_status(self):
        session, _ = self.fetch([FakeResponse(503)] * 3)
        with self.assertRaises(SourceRefreshError) as caught:
            self.run_fetch(session)
        self.assertEqual(caught.exception.reason, 'http_503')
        self.assertEqual(len(session.calls), 3)

    def test_not_found_is_not_retried(self):
        session, sleeps = self.fetch([FakeResponse(404)])
        with self.assertRaises(SourceRefreshError) as caught:
            self.run_fetch(session)
        self.assertEqual(caught.exception.reason, 'http_404')
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(sleeps, [])

    def test_attempt_timeout_is_capped_by_remaining_source_budget(self):
        clock = [0]
        session, _ = self.fetch([FakeResponse(503), FakeResponse(200, 'ok')], clock=clock)
        self.clock_step[0] = 50
        self.assertEqual(self.run_fetch(session), 'ok')
        self.assertEqual(session.calls[0]['timeout'].total, 60)
        self.assertEqual(session.calls[1]['timeout'].total, 40)

    def test_exhausted_budget_stops_retrying_and_keeps_last_reason(self):
        clock = [0]
        session, _ = self.fetch([FakeResponse(503), FakeResponse(200, 'never used')], clock=clock)
        self.clock_step[0] = 100
        with self.assertRaises(SourceRefreshError) as caught:
            self.run_fetch(session)
        self.assertEqual(caught.exception.reason, 'http_503')
        self.assertEqual(len(session.calls), 1)

    def test_larger_configured_timeout_is_not_cut_to_the_default_budget(self):
        session, _ = self.fetch([FakeResponse(200, 'big')], clock=[0])
        self.assertEqual(self.run_fetch(session, _source(timeout_seconds=120)), 'big')
        self.assertEqual(session.calls[0]['timeout'].total, 120)

    def test_default_budget_is_ninety_seconds(self):
        self.assertEqual(refresh.MAX_SOURCE_SECONDS, 90)


if __name__ == '__main__':
    unittest.main()
