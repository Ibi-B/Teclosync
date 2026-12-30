import asyncio
import json
import os
import tempfile
import unittest

from teclosync import refresh

URLS = refresh.LOGO_UPSTREAM_URLS
CDN = 'https://cdn.worldwide-tv.dev/database/logos/'

WW_LOGOS = [{'channel': 'c', 'iptv': 'A.fr', 'parent': None, 'variant': None, 'url': CDN + 'c.png'}]
WW_CHANNELS_ENVELOPE = {'version': 3, 'channels': [{'id': 'c', 'iptv': 'A.fr', 'iptv_ids': ['A.fr']}]}
IPTV_LOGOS = [{
    'channel': 'A.fr', 'feed': None, 'in_use': True, 'tags': [], 'width': 512,
    'height': 512, 'format': 'PNG', 'url': 'https://i.example.org/a.png',
}]
IPTV_CHANNELS = [{'id': 'A.fr', 'name': 'A', 'country': 'FR', 'closed': None}]
GOOD = {
    'worldwide_logos': WW_LOGOS,
    'worldwide_channels': WW_CHANNELS_ENVELOPE,
    'iptv_logos': IPTV_LOGOS,
    'iptv_channels': IPTV_CHANNELS,
}


class FakeResponse:
    def __init__(self, status=200, body=None, content_type='application/json'):
        self.status = status
        self.body = body if isinstance(body, str) else json.dumps(body)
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
        if name in self.overrides:
            return self.overrides[name]
        return FakeResponse(body=GOOD[name])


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
        body = {'logos': [], 'count': 0, 'generated': 'now'}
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


class EnvelopeAndRowTests(unittest.TestCase):
    def test_worldwide_channels_envelope_is_accepted_and_summarised(self):
        index, failures = load(FakeSession())
        self.assertEqual({}, failures)
        self.assertEqual(1, index.totals['worldwide_default_logos'])
        self.assertEqual(1, index.totals['worldwide_channels_with_iptv_key'])
        self.assertEqual(1, index.totals['iptv_org_logo_keys'])
        self.assertEqual('3', index.totals['worldwide_channels_envelope_version'])
        self.assertEqual(0, index.totals['rows_skipped'])
        self.assertNotIn('worldwide_logos_first_row_keys', index.totals)

    def test_bare_list_is_still_accepted_for_worldwide_channels(self):
        session = FakeSession({'worldwide_channels': FakeResponse(body=WW_CHANNELS_ENVELOPE['channels'])})
        index, failures = load(session)
        self.assertIsNotNone(index)
        self.assertEqual('', index.totals['worldwide_channels_envelope_version'])

    def test_envelope_without_channels_list_is_rejected_by_name(self):
        body = {'version': 3, 'items': []}
        session = FakeSession({'worldwide_channels': FakeResponse(body=body)})
        index, failures = load(session)
        self.assertIsNone(index)
        self.assertEqual(
            {'worldwide_channels': 'envelope_missing_channels keys=version,items content_type=application/json'},
            failures,
        )

    def test_empty_channels_list_is_rejected(self):
        session = FakeSession({'worldwide_channels': FakeResponse(body={'version': 3, 'channels': []})})
        index, failures = load(session)
        self.assertIsNone(index)
        self.assertEqual({'worldwide_channels': 'empty_list content_type=application/json'}, failures)

    def test_dict_envelope_is_not_accepted_for_other_sources(self):
        session = FakeSession({'iptv_channels': FakeResponse(body={'version': 1, 'channels': IPTV_CHANNELS})})
        index, failures = load(session)
        self.assertIsNone(index)
        self.assertEqual(
            {'iptv_channels': 'top_level=dict keys=version,channels content_type=application/json'},
            failures,
        )

    def test_channels_without_ids_are_rejected_with_first_row_keys(self):
        rows = [{'slug': 'x', 'name': 'X'}, 'junk']
        session = FakeSession({'worldwide_channels': FakeResponse(body={'version': 3, 'channels': rows})})
        index, failures = load(session)
        self.assertIsNone(index)
        self.assertEqual(
            {'worldwide_channels': 'rows_missing_id first_row_keys=name,slug content_type=application/json'},
            failures,
        )

    def test_logo_rows_need_channel_and_url(self):
        rows = [{'channel': 'c', 'iptv': 'A.fr'}]
        session = FakeSession({'worldwide_logos': FakeResponse(body=rows)})
        index, failures = load(session)
        self.assertIsNone(index)
        self.assertEqual(
            {'worldwide_logos': 'rows_missing_channel+url first_row_keys=channel,iptv content_type=application/json'},
            failures,
        )

    def test_malformed_rows_are_skipped_not_fatal(self):
        channels = {'version': 3, 'channels': ['junk', {'name': 'no id'}, {'id': 'c', 'iptv': 'A.fr'}]}
        session = FakeSession({'worldwide_channels': FakeResponse(body=channels)})
        index, failures = load(session)
        self.assertEqual({}, failures)
        self.assertIsNotNone(index)
        self.assertEqual(2, index.totals['rows_skipped'])
        self.assertEqual(1, index.totals['worldwide_channels_with_iptv_key'])

    def test_key_drift_reports_key_names_only(self):
        channels = {'version': 3, 'channels': [{'id': 'c', 'iptv_id': 'SECRET-VALUE'}]}
        session = FakeSession({'worldwide_channels': FakeResponse(body=channels)})
        index, failures = load(session)
        self.assertEqual({}, failures)
        self.assertEqual(0, index.totals['worldwide_channels_with_iptv_key'])
        self.assertEqual('id,iptv_id', index.totals['worldwide_channels_first_row_keys'])
        self.assertEqual('channel,iptv,parent,url,variant', index.totals['worldwide_logos_first_row_keys'])
        self.assertNotIn('SECRET-VALUE', json.dumps(index.totals))

    def test_zero_default_logos_also_reports_key_names(self):
        logos = [{'channel': 'c', 'iptv': 'A.fr', 'variant': 'white', 'url': CDN + 'c.white.png'}]
        session = FakeSession({'worldwide_logos': FakeResponse(body=logos)})
        index, _ = load(session)
        self.assertEqual(0, index.totals['worldwide_default_logos'])
        self.assertIn('worldwide_logos_first_row_keys', index.totals)


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.saved = {
            key: os.environ.pop(key, None)
            for key in (refresh.LOGO_ENRICHMENT_ENV, refresh.LOGO_ENRICHMENT_REPORT_ENV)
        }
        self.original = refresh.load_logo_enrichment_index

    def tearDown(self):
        refresh.load_logo_enrichment_index = self.original
        refresh._LOGO_FAILURES.clear()
        for key, value in self.saved.items():
            os.environ.pop(key, None)
            if value is not None:
                os.environ[key] = value

    def test_report_carries_the_failure_details(self):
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

    def test_report_carries_the_index_summary_on_success(self):
        index, _ = load(FakeSession())
        with tempfile.TemporaryDirectory() as tmp:
            report = os.path.join(tmp, 'report.json')
            os.environ[refresh.LOGO_ENRICHMENT_REPORT_ENV] = report
            result = asyncio.run(
                refresh.refresh_sources(None, [], 'run', heartbeat_seconds=0, enrichment=index)
            )
            self.assertEqual(0, result['logo_enrichment']['records'])
            with open(report, encoding='utf-8') as stream:
                written = json.load(stream)
        self.assertEqual(1, written['worldwide_default_logos'])
        self.assertEqual(1, written['worldwide_channels_with_iptv_key'])
        self.assertEqual('3', written['worldwide_channels_envelope_version'])
        self.assertEqual(0, written['filled'])


if __name__ == '__main__':
    unittest.main()
