import asyncio
import json
import os
import tempfile
import unittest

from teclosync import refresh

NAMES = list(refresh.LOGO_UPSTREAM_URLS)
URLS = refresh.LOGO_UPSTREAM_URLS
GOOD_BODY = json.dumps([{'id': 'x'}])


class FakeResponse:
    def __init__(self, status=200, body=GOOD_BODY, content_type='application/json'):
        self.status = status
        self.body = body
        self.headers = {'Content-Type': content_type} if content_type is not None else {}

    async def text(self, **kwargs):
        return self.body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeSession:
    def __init__(self, overrides=None):
        self.overrides = overrides or {}
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        name = next(key for key, value in URLS.items() if value == url)
        return self.overrides.get(name, FakeResponse())


def load(session):
    index = asyncio.run(refresh.load_logo_enrichment_index(session))
    return index, dict(refresh._LOGO_FAILURES)


class UpstreamDiagnosticsTests(unittest.TestCase):
    def test_all_four_requests_send_the_explicit_headers(self):
        session = FakeSession()
        index, failures = load(session)
        self.assertIsNotNone(index)
        self.assertEqual({}, failures)
        self.assertEqual(sorted(URLS.values()), sorted(url for url, _ in session.calls))
        for _, kwargs in session.calls:
            headers = kwargs['headers']
            self.assertEqual(
                'Teclosync/1.0 (+https://github.com/Ibi-B/Teclosync)',
                headers['User-Agent'],
            )
            self.assertEqual('application/json', headers['Accept'])

    def test_http_status_names_the_source_with_content_type(self):
        session = FakeSession({'worldwide_logos': FakeResponse(403, 'blocked', 'text/html; charset=UTF-8')})
        index, failures = load(session)
        self.assertIsNone(index)
        self.assertEqual({'worldwide_logos': 'http_403 content_type=text/html; charset=UTF-8'}, failures)

    def test_invalid_json_names_the_source_and_never_includes_the_body(self):
        session = FakeSession({'iptv_channels': FakeResponse(200, '<html>SECRET-BODY</html>', 'text/html')})
        index, failures = load(session)
        self.assertIsNone(index)
        self.assertEqual({'iptv_channels': 'invalid_json content_type=text/html'}, failures)
        self.assertNotIn('SECRET-BODY', json.dumps(failures))

    def test_wrong_top_level_shape_reports_type_and_keys(self):
        body = json.dumps({'logos': [], 'count': 0, 'generated': 'now'})
        session = FakeSession({'worldwide_logos': FakeResponse(200, body)})
        index, failures = load(session)
        self.assertIsNone(index)
        self.assertEqual(
            {'worldwide_logos': 'top_level=dict keys=logos,count,generated content_type=application/json'},
            failures,
        )

    def test_empty_list_and_missing_content_type(self):
        session = FakeSession({'iptv_logos': FakeResponse(200, '[]', None)})
        index, failures = load(session)
        self.assertIsNone(index)
        self.assertEqual({'iptv_logos': 'empty_list'}, failures)

    def test_failures_are_independent_and_all_sources_are_still_requested(self):
        session = FakeSession({
            'worldwide_logos': FakeResponse(503, '', 'text/plain'),
            'iptv_logos': FakeResponse(200, 'nope', 'text/plain'),
        })
        index, failures = load(session)
        self.assertIsNone(index)
        self.assertEqual({'worldwide_logos', 'iptv_logos'}, set(failures))
        self.assertEqual(4, len(session.calls))

    def test_one_failure_means_no_partial_index(self):
        session = FakeSession({'worldwide_channels': FakeResponse(404, '', 'text/plain')})
        index, _ = load(session)
        self.assertIsNone(index)

    def test_request_exception_is_reported_by_type_only(self):
        class Boom(FakeSession):
            def get(self, url, **kwargs):
                if url == URLS['iptv_logos']:
                    raise ConnectionResetError('secret detail')
                return super().get(url, **kwargs)

        index, failures = load(Boom())
        self.assertIsNone(index)
        self.assertEqual({'iptv_logos': 'ConnectionResetError'}, failures)

    def test_report_carries_the_failure_details(self):
        saved = {
            key: os.environ.pop(key, None)
            for key in (refresh.LOGO_ENRICHMENT_ENV, refresh.LOGO_ENRICHMENT_REPORT_ENV)
        }
        original = refresh.load_logo_enrichment_index
        try:
            with tempfile.TemporaryDirectory() as tmp:
                report = os.path.join(tmp, 'report.json')
                os.environ[refresh.LOGO_ENRICHMENT_ENV] = '1'
                os.environ[refresh.LOGO_ENRICHMENT_REPORT_ENV] = report

                async def failing(session):
                    refresh._LOGO_FAILURES['worldwide_logos'] = 'http_403 content_type=text/html'
                    return None

                refresh.load_logo_enrichment_index = failing
                result = asyncio.run(refresh.refresh_sources(None, [], 'run', heartbeat_seconds=0))
                self.assertNotIn('logo_enrichment', result)
                with open(report, encoding='utf-8') as stream:
                    self.assertEqual(
                        {'unavailable': 1, 'failed': {'worldwide_logos': 'http_403 content_type=text/html'}},
                        json.load(stream),
                    )
        finally:
            refresh.load_logo_enrichment_index = original
            refresh._LOGO_FAILURES.clear()
            for key, value in saved.items():
                os.environ.pop(key, None)
                if value is not None:
                    os.environ[key] = value


if __name__ == '__main__':
    unittest.main()
