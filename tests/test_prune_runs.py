import unittest
from datetime import datetime, timedelta, timezone

from teclosync.prune_runs import plan_prune, pointer_run_id

BASE = 'telclosync/state'
NOW = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
OLD = NOW - timedelta(hours=5)


def obj(key, size=10, modified=OLD):
    return {'Key': f'{BASE}/{key}', 'Size': size, 'LastModified': modified}


class PrunePlanTests(unittest.TestCase):
    def objects(self):
        return [
            obj('current/current.json', 1),
            obj('previous/current.json', 1),
            obj('current/run-3/manifest.json'),
            obj('current/run-3/teclo-sync.db.zst', 100),
            obj('current/run-2/manifest.json'),
            obj('current/run-2/teclo-sync.db.zst', 100),
            obj('previous/run-2/manifest.json'),
            obj('previous/run-1/manifest.json'),
            obj('previous/run-1/teclo-sync.db.zst', 100),
            obj('releases/run-3/manifest.json'),
            obj('releases/run-0/teclo-sync.db', 400),
            obj('archive/run-0/manifest.json'),
            obj('state/teclo-sync.db', 999),
        ]

    def test_only_unreferenced_runs_are_planned(self):
        plan = plan_prune(
            self.objects(), BASE, {'current': 'run-3', 'previous': 'run-2'}, now=NOW,
        )
        planned = {(e['slot'], e['run_id']) for e in plan['delete']}
        self.assertEqual(
            planned,
            {('current', 'run-2'), ('previous', 'run-1'), ('releases', 'run-3'), ('releases', 'run-0')},
        )

    def test_archive_legacy_state_and_pointers_are_never_planned(self):
        plan = plan_prune(
            self.objects(), BASE, {'current': 'run-3', 'previous': 'run-2'}, now=NOW,
        )
        keys = {key for entry in plan['delete'] for key in entry['keys']}
        self.assertFalse(any(key.startswith((f'{BASE}/archive/', f'{BASE}/state/')) for key in keys))
        self.assertFalse(any(key.endswith('current.json') for key in keys))

    def test_recent_runs_are_skipped(self):
        objects = self.objects() + [obj('releases/run-4/manifest.json', modified=NOW - timedelta(minutes=5))]
        plan = plan_prune(objects, BASE, {'current': 'run-3', 'previous': 'run-2'}, now=NOW)
        self.assertEqual([(e['slot'], e['run_id']) for e in plan['skipped_recent']], [('releases', 'run-4')])
        self.assertNotIn(('releases', 'run-4'), {(e['slot'], e['run_id']) for e in plan['delete']})

    def test_pointer_must_reference_its_own_slot(self):
        good = {
            'run_id': 'run-3',
            'manifest_key': f'{BASE}/current/run-3/manifest.json',
            'state_key': f'{BASE}/current/run-3/teclo-sync.db.zst',
        }
        self.assertEqual(pointer_run_id(good, BASE, 'current'), 'run-3')
        bad = {**good, 'state_key': f'{BASE}/releases/run-3/teclo-sync.db.zst'}
        with self.assertRaises(RuntimeError):
            pointer_run_id(bad, BASE, 'current')


if __name__ == '__main__':
    unittest.main()
