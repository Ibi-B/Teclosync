import asyncio
import copy
import json
import os
import tempfile
import unittest

from teclosync import refresh
from teclosync.logo_enrichment import (
    build_index,
    enrich_records,
    is_safe_https_url,
    normalize_name,
    parse_tvg_id,
)

CDN = 'https://cdn.worldwide-tv.dev/database/logos/'


def ww_logo(channel, iptv=None, variant=None, parent=None, url=None):
    suffix = '.white.png' if variant else '.png'
    return {
        'channel': channel,
        'iptv': iptv,
        'parent': parent,
        'variant': variant,
        'url': url if url is not None else f'{CDN}{channel}{suffix}',
    }


def ww_channel(channel, iptv=None, iptv_ids=None, parent=None):
    return {'id': channel, 'iptv': iptv, 'iptv_ids': iptv_ids or [], 'parent': parent}


def iptv_logo(channel, feed=None, url=None, fmt='PNG', width=512, height=512, in_use=True):
    return {
        'channel': channel,
        'feed': feed,
        'in_use': in_use,
        'tags': [],
        'width': width,
        'height': height,
        'format': fmt,
        'url': url or f'https://img.example.org/{channel}.{fmt.lower()}',
    }


def iptv_channel(channel, name, country, closed=None):
    return {'id': channel, 'name': name, 'country': country, 'closed': closed}


def make_index(ww_logos=None, ww_channels=None, logos=None, channels=None):
    return build_index(
        ww_logos or [ww_logo('ch_dummy')],
        ww_channels or [ww_channel('ch_dummy')],
        logos or [iptv_logo('Dummy.zz')],
        channels or [iptv_channel('Dummy.zz', 'Dummy', 'ZZ')],
    )


def rec(tvg_id='', logo='', name='Name', country=''):
    return {
        'channel_key': 'key-' + (tvg_id or name),
        'source_id': 'src',
        'name': name,
        'tvg_id': tvg_id,
        'tvg_name': '',
        'tvg_logo': logo,
        'group_title': 'News',
        'country': country,
        'language': 'en',
        'stream_url': 'https://s.example.org/a.m3u8',
    }


def logo_for(index, record):
    records, stats = enrich_records([record], index)
    return records[0]['tvg_logo'], stats


class FillRuleTests(unittest.TestCase):
    def test_existing_logo_is_never_replaced(self):
        index = make_index(
            ww_logos=[ww_logo('ch_a', iptv='A.fr')],
            logos=[iptv_logo('A.fr')],
        )
        value, stats = logo_for(index, rec('A.fr', logo='https://mine.example.org/a.png'))
        self.assertEqual('https://mine.example.org/a.png', value)
        self.assertEqual(1, stats['kept_existing'])
        self.assertEqual(0, stats['filled'])

    def test_only_tvg_logo_changes_and_input_is_not_mutated(self):
        index = make_index(ww_logos=[ww_logo('ch_a', iptv='A.fr')])
        original = [rec('A.fr')]
        snapshot = copy.deepcopy(original)
        enriched, _ = enrich_records(original, index)
        self.assertEqual(snapshot, original)
        expected = dict(snapshot[0], tvg_logo=CDN + 'ch_a.png')
        self.assertEqual(expected, enriched[0])

    def test_second_pass_is_a_no_op(self):
        index = make_index(ww_logos=[ww_logo('ch_a', iptv='A.fr')])
        first, _ = enrich_records([rec('A.fr'), rec('Nope.fr')], index)
        second, stats = enrich_records(first, index)
        self.assertEqual(first, second)
        self.assertEqual(0, stats['filled'])

    def test_missing_index_returns_records_unchanged(self):
        records = [rec('A.fr')]
        enriched, stats = enrich_records(records, None)
        self.assertIs(records, enriched)
        self.assertEqual(0, stats['records'])

    def test_non_dict_record_is_left_alone_and_counted(self):
        index = make_index()
        enriched, stats = enrich_records(['odd'], index)
        self.assertEqual(['odd'], enriched)
        self.assertEqual(1, stats['errors'])

    def test_worldwide_beats_iptv_org(self):
        index = make_index(
            ww_logos=[ww_logo('ch_a', iptv='A.fr')],
            logos=[iptv_logo('A.fr')],
        )
        value, stats = logo_for(index, rec('A.fr'))
        self.assertEqual(CDN + 'ch_a.png', value)
        self.assertEqual(1, stats['filled_worldwide'])

    def test_iptv_org_is_used_when_worldwide_has_nothing(self):
        index = make_index(logos=[iptv_logo('B.fr', url='https://img.example.org/b.png')])
        value, stats = logo_for(index, rec('B.fr'))
        self.assertEqual('https://img.example.org/b.png', value)
        self.assertEqual(1, stats['filled_iptv_org'])

    def test_unknown_id_stays_empty(self):
        value, stats = logo_for(make_index(), rec('Unknown.fr'))
        self.assertEqual('', value)
        self.assertEqual(1, stats['no_match'])

    def test_edition_falls_back_to_channel_then_to_parent(self):
        index = make_index(
            ww_logos=[
                ww_logo('ch_main', iptv='Main.fr'),
                ww_logo('ch_ed', iptv='Other.fr@Alsace', url=CDN + 'ignored-not-default.png', variant='white'),
            ],
            ww_channels=[ww_channel('ch_ed', parent='ch_main'), ww_channel('ch_main')],
        )
        self.assertEqual(CDN + 'ch_main.png', logo_for(index, rec('Main.fr@Alsace'))[0])
        self.assertEqual(CDN + 'ch_main.png', logo_for(index, rec('Other.fr@Alsace'))[0])

    def test_worldwide_edition_with_own_default_logo_wins_over_channel(self):
        index = make_index(
            ww_logos=[ww_logo('ch_main', iptv='Main.fr'), ww_logo('ch_ed', iptv='Main.fr@Alsace')],
        )
        self.assertEqual(CDN + 'ch_ed.png', logo_for(index, rec('Main.fr@Alsace'))[0])

    def test_only_default_variant_is_used_from_worldwide(self):
        white_only = make_index(
            ww_logos=[ww_logo('ch_a', iptv='A.fr', variant='white')],
            logos=[iptv_logo('A.fr', url='https://img.example.org/a.png')],
        )
        self.assertEqual('https://img.example.org/a.png', logo_for(white_only, rec('A.fr'))[0])
        both = make_index(
            ww_logos=[ww_logo('ch_a', iptv='A.fr', variant='white'), ww_logo('ch_a', iptv='A.fr')],
        )
        self.assertEqual(CDN + 'ch_a.png', logo_for(both, rec('A.fr'))[0])

    def test_worldwide_accepts_only_cdn_urls(self):
        raw = 'https://raw.githubusercontent.com/worldwide-tv-logos/database/main/logos/ch_a.png'
        index = make_index(
            ww_logos=[
                ww_logo('ch_a', iptv='A.fr', url=raw),
                ww_logo('ch_b', iptv='B.fr', url='http://cdn.worldwide-tv.dev/database/logos/ch_b.png'),
                ww_logo('ch_c', iptv='C.fr', url='https://cdn.worldwide-tv.dev/other/ch_c.png'),
            ],
        )
        for tvg_id in ('A.fr', 'B.fr', 'C.fr'):
            self.assertEqual('', logo_for(index, rec(tvg_id))[0])

    def test_relative_worldwide_url_joins_the_cdn_base(self):
        index = make_index(ww_logos=[ww_logo('ch_a', iptv='A.fr', url='logos/ch_a.png')])
        self.assertEqual(CDN + 'ch_a.png', logo_for(index, rec('A.fr'))[0])

    def test_current_iptv_id_beats_legacy_claim(self):
        index = make_index(
            ww_logos=[ww_logo('ch_new', iptv='A.fr'), ww_logo('ch_old')],
            ww_channels=[ww_channel('ch_new', iptv='A.fr'), ww_channel('ch_old', iptv_ids=['A.fr'])],
        )
        self.assertEqual(CDN + 'ch_new.png', logo_for(index, rec('A.fr'))[0])

    def test_legacy_id_is_used_when_it_is_unambiguous(self):
        index = make_index(
            ww_logos=[ww_logo('ch_old')],
            ww_channels=[ww_channel('ch_old', iptv='New.fr', iptv_ids=['Old.fr'])],
        )
        self.assertEqual(CDN + 'ch_old.png', logo_for(index, rec('Old.fr'))[0])

    def test_ambiguous_worldwide_claims_are_skipped_and_counted(self):
        index = make_index(
            ww_logos=[ww_logo('ch_x', iptv='A.fr'), ww_logo('ch_y', iptv='A.fr')],
            logos=[iptv_logo('A.fr', url='https://img.example.org/a.png')],
        )
        value, stats = logo_for(index, rec('A.fr'))
        self.assertEqual('https://img.example.org/a.png', value)
        self.assertEqual(1, stats['collisions_skipped'])
        index = make_index(ww_logos=[ww_logo('ch_x', iptv='A.fr'), ww_logo('ch_y', iptv='A.fr')])
        value, stats = logo_for(index, rec('A.fr'))
        self.assertEqual('', value)
        self.assertEqual(1, stats['collisions_skipped'])
        self.assertEqual(0, stats['no_match'])

    def test_name_and_country_match_only_without_tvg_id(self):
        index = make_index(
            ww_logos=[ww_logo('ch_a', iptv='Alpha.se')],
            channels=[iptv_channel('Alpha.se', 'Alpha TV', 'SE')],
        )
        value, stats = logo_for(index, rec(name='ALPHA  tv!', country='se'))
        self.assertEqual(CDN + 'ch_a.png', value)
        self.assertEqual(1, stats['filled_by_name'])
        self.assertEqual('', logo_for(index, rec('Unrelated.se', name='Alpha TV', country='se'))[0])

    def test_name_match_skips_missing_country_closed_channels_and_collisions(self):
        index = make_index(
            logos=[iptv_logo('Alpha.se', url='https://img.example.org/a.png')],
            channels=[
                iptv_channel('Alpha.se', 'Alpha TV', 'SE'),
                iptv_channel('Beta.se', 'Beta', 'SE', closed='2020-01-01'),
                iptv_channel('Gamma.se', 'Gamma', 'SE'),
                iptv_channel('Gamma2.se', 'Gamma', 'SE'),
            ],
        )
        self.assertEqual('', logo_for(index, rec(name='Alpha TV'))[0])
        self.assertEqual('', logo_for(index, rec(name='Beta', country='se'))[0])
        value, stats = logo_for(index, rec(name='Gamma', country='se'))
        self.assertEqual('', value)
        self.assertEqual(1, stats['collisions_skipped'])

    def test_exact_id_is_never_replaced_by_a_name_match(self):
        index = make_index(
            logos=[iptv_logo('Alpha.se', url='https://img.example.org/alpha.png')],
            channels=[iptv_channel('Alpha.se', 'Alpha TV', 'SE')],
        )
        value, _ = logo_for(index, rec('Unknown.se', name='Alpha TV', country='se'))
        self.assertEqual('', value)


class IptvOrgSelectionTests(unittest.TestCase):
    def pick(self, rows, tvg_id='A.fr'):
        return logo_for(make_index(logos=rows), rec(tvg_id))[0]

    def test_active_webp_beats_deprecated_png(self):
        value = self.pick([
            iptv_logo('A.fr', url='https://i.example.org/old.png', fmt='PNG', in_use=False),
            iptv_logo('A.fr', url='https://i.example.org/new.webp', fmt='WebP', in_use=True),
        ])
        self.assertEqual('https://i.example.org/new.webp', value)

    def test_format_order_is_png_then_webp_then_jpeg(self):
        rows = [
            iptv_logo('A.fr', url='https://i.example.org/c.jpg', fmt='JPEG'),
            iptv_logo('A.fr', url='https://i.example.org/b.webp', fmt='WebP'),
        ]
        self.assertEqual('https://i.example.org/b.webp', self.pick(rows))
        rows.append(iptv_logo('A.fr', url='https://i.example.org/a.png', fmt='PNG'))
        self.assertEqual('https://i.example.org/a.png', self.pick(rows))

    def test_svg_http_and_extreme_aspect_are_excluded(self):
        rows = [
            iptv_logo('A.fr', url='https://i.example.org/a.svg', fmt='SVG'),
            iptv_logo('A.fr', url='http://i.example.org/a.png'),
            iptv_logo('A.fr', url='https://i.example.org/wide.png', width=1000, height=300),
            iptv_logo('A.fr', url='https://i.example.org/nofmt.png', fmt=None),
            iptv_logo('A.fr', url='https://i.example.org/ok.png', width=900, height=300),
        ]
        self.assertEqual('https://i.example.org/ok.png', self.pick(rows))
        self.assertEqual('', self.pick(rows[:4]))

    def test_width_closest_to_512_then_url_ascending(self):
        rows = [
            iptv_logo('A.fr', url='https://i.example.org/w1000.png', width=1000, height=1000),
            iptv_logo('A.fr', url='https://i.example.org/w480.png', width=480, height=480),
            iptv_logo('A.fr', url='https://i.example.org/w600.png', width=600, height=600),
        ]
        self.assertEqual('https://i.example.org/w480.png', self.pick(rows))
        ties = [
            iptv_logo('A.fr', url='https://i.example.org/b.png'),
            iptv_logo('A.fr', url='https://i.example.org/a.png'),
        ]
        self.assertEqual('https://i.example.org/a.png', self.pick(ties))
        self.assertEqual('https://i.example.org/a.png', self.pick(list(reversed(ties))))

    def test_exact_feed_then_channel_level(self):
        rows = [
            iptv_logo('A.fr', url='https://i.example.org/channel.png'),
            iptv_logo('A.fr', feed='Alsace', url='https://i.example.org/alsace.png'),
        ]
        self.assertEqual('https://i.example.org/alsace.png', self.pick(rows, 'A.fr@Alsace'))
        self.assertEqual('https://i.example.org/channel.png', self.pick(rows, 'A.fr@Other'))
        self.assertEqual('https://i.example.org/channel.png', self.pick(rows, 'A.fr'))
        only_feed = [rows[1]]
        self.assertEqual('', self.pick(only_feed, 'A.fr'))


class HelperTests(unittest.TestCase):
    def test_url_safety(self):
        self.assertTrue(is_safe_https_url('https://img.example.org/a.png'))
        for bad in (
            'http://img.example.org/a.png',
            'https://user:pw@img.example.org/a.png',
            'https://localhost/a.png',
            'https://192.168.1.4/a.png',
            'https://img.example.org/a.png?token=abc',
            'https://nodot/a.png',
            '',
            None,
        ):
            self.assertFalse(is_safe_https_url(bad), bad)

    def test_parse_and_normalize(self):
        self.assertEqual(('A.fr', 'Alsace'), parse_tvg_id('A.fr@Alsace'))
        self.assertEqual(('A.fr', None), parse_tvg_id(' A.fr '))
        self.assertEqual((None, None), parse_tvg_id(''))
        self.assertEqual('cafetv', normalize_name('Café  TV!'))

    def test_unusable_upstream_payloads_are_rejected(self):
        good = ([ww_logo('c')], [ww_channel('c')], [iptv_logo('A.fr')], [iptv_channel('A.fr', 'A', 'FR')])
        for position in range(4):
            for bad in ([], {}, None):
                args = list(good)
                args[position] = bad
                with self.assertRaises(ValueError):
                    build_index(*args)


M3U = """#EXTM3U
#EXTINF:-1 tvg-id="A.fr" tvg-logo="https://own.example.org/a.png",Has Logo
https://s.example.org/a.m3u8
#EXTINF:-1 tvg-id="B.fr",Needs Logo
https://s.example.org/b.m3u8
#EXTINF:-1 tvg-id="Z.fr",No Match
https://s.example.org/z.m3u8
"""


class WiringTests(unittest.TestCase):
    SOURCE = {'id': 'iptv-org-sweden', 'region': 'se'}

    def test_ingest_keeps_keys_and_changes_only_empty_logos(self):
        index = make_index(
            ww_logos=[ww_logo('ch_b', iptv='B.fr'), ww_logo('ch_a', iptv='A.fr')],
        )
        off = refresh.ingest_m3u(self.SOURCE, 'u', M3U, 'run')
        on = refresh.ingest_m3u(self.SOURCE, 'u', M3U, 'run', enrichment=index)
        self.assertEqual([r['channel_key'] for r in off], [r['channel_key'] for r in on])
        for before, after in zip(off, on):
            self.assertEqual(
                {k: v for k, v in before.items() if k != 'tvg_logo'},
                {k: v for k, v in after.items() if k != 'tvg_logo'},
            )
        self.assertEqual(
            ['https://own.example.org/a.png', CDN + 'ch_b.png', ''],
            [r['tvg_logo'] for r in on],
        )
        self.assertEqual(['https://own.example.org/a.png', '', ''], [r['tvg_logo'] for r in off])

    def test_fetch_failure_means_no_index(self):
        class Failing:
            def get(self, *args, **kwargs):
                raise OSError('boom')

        self.assertIsNone(asyncio.run(refresh.load_logo_enrichment_index(Failing())))

    def test_http_error_means_no_index(self):
        class Response:
            status = 503

            async def text(self, **kwargs):
                return '[]'

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        class Session:
            def get(self, *args, **kwargs):
                return Response()

        self.assertIsNone(asyncio.run(refresh.load_logo_enrichment_index(Session())))

    def test_successful_fetch_builds_index(self):
        payloads = {
            refresh.LOGO_UPSTREAM_URLS['worldwide_logos']: [ww_logo('ch_a', iptv='A.fr')],
            refresh.LOGO_UPSTREAM_URLS['worldwide_channels']: [ww_channel('ch_a')],
            refresh.LOGO_UPSTREAM_URLS['iptv_logos']: [iptv_logo('A.fr')],
            refresh.LOGO_UPSTREAM_URLS['iptv_channels']: [iptv_channel('A.fr', 'A', 'FR')],
        }

        class Response:
            status = 200

            def __init__(self, body):
                self.body = body

            async def text(self, **kwargs):
                return json.dumps(self.body)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        class Session:
            def get(self, url, **kwargs):
                return Response(payloads[url])

        index = asyncio.run(refresh.load_logo_enrichment_index(Session()))
        self.assertIsNotNone(index)
        self.assertEqual(CDN + 'ch_a.png', logo_for(index, rec('A.fr'))[0])

    def test_refresh_sources_is_off_by_default_and_reports_when_on(self):
        saved = {
            key: os.environ.pop(key, None)
            for key in (refresh.LOGO_ENRICHMENT_ENV, refresh.LOGO_ENRICHMENT_REPORT_ENV)
        }
        try:
            result = asyncio.run(refresh.refresh_sources(None, [], 'run', heartbeat_seconds=0))
            self.assertNotIn('logo_enrichment', result)
            with tempfile.TemporaryDirectory() as tmp:
                report = os.path.join(tmp, 'out', 'report.json')
                os.environ[refresh.LOGO_ENRICHMENT_ENV] = '1'
                os.environ[refresh.LOGO_ENRICHMENT_REPORT_ENV] = report
                original = refresh.load_logo_enrichment_index

                async def unavailable(session):
                    return None

                refresh.load_logo_enrichment_index = unavailable
                try:
                    result = asyncio.run(refresh.refresh_sources(None, [], 'run', heartbeat_seconds=0))
                finally:
                    refresh.load_logo_enrichment_index = original
                self.assertNotIn('logo_enrichment', result)
                with open(report, encoding='utf-8') as stream:
                    self.assertEqual({'unavailable': 1}, json.load(stream))
                result = asyncio.run(
                    refresh.refresh_sources(None, [], 'run', heartbeat_seconds=0, enrichment=make_index())
                )
                self.assertEqual(0, result['logo_enrichment']['records'])
        finally:
            for key, value in saved.items():
                os.environ.pop(key, None)
                if value is not None:
                    os.environ[key] = value


if __name__ == '__main__':
    unittest.main()
