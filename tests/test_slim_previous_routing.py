import unittest
from unittest.mock import patch

from teclosync.external_state import SnapshotStore
from teclosync.retention import StateRotator


class StubSnapshotStore(SnapshotStore):
    """A SnapshotStore without R2: pointer and copy methods are in memory."""

    def __init__(self):
        self.prefix = ''
        self.pointers = {}
        self.full_copies = []
        self.deleted_prefixes = []

    def read_current_pointer(self):
        return self.pointers.get('current/current.json')

    def read_previous_pointer(self):
        return self.pointers.get('previous/current.json')

    def copy_release(self, pointer, destination):
        self.full_copies.append((destination, pointer['run_id']))
        return self._copied(pointer, destination)

    @staticmethod
    def _copied(pointer, destination):
        run_id = pointer['run_id']
        return {
            **pointer,
            'manifest_key': f'{destination}/{run_id}/manifest.json',
            'state_key': f'{destination}/{run_id}/teclo-sync.db.zst',
        }

    def archive_release(self, pointer):
        return {'run_id': pointer['run_id'], 'manifest_key': f'archive/{pointer["run_id"]}/manifest.json'}

    def write_pointer(self, name, payload):
        self.pointers[name] = payload

    def delete_pointer(self, name):
        self.pointers.pop(name, None)

    def delete_prefix(self, prefix):
        self.deleted_prefixes.append(prefix)
        return 1


def release(run_id):
    return {
        'run_id': run_id,
        'manifest_key': f'releases/{run_id}/manifest.json',
        'state_key': f'releases/{run_id}/teclo-sync.db.zst',
        'state_sha256': 'a' * 64,
    }


class SlimPreviousRoutingTests(unittest.TestCase):
    def test_the_real_store_gets_a_slim_previous_and_a_full_current(self):
        store = StubSnapshotStore()
        slim_calls = []

        def slim_copy(target, pointer, destination):
            slim_calls.append((destination, pointer['run_id']))
            return StubSnapshotStore._copied(pointer, destination)

        with patch('teclosync.retention.copy_slim_release', side_effect=slim_copy):
            rotator = StateRotator(store)
            rotator.promote(release('run-1'))
            rotator.promote(release('run-2'))

        self.assertEqual(slim_calls, [('previous', 'run-1')])
        self.assertEqual(
            store.full_copies,
            [('current', 'run-1'), ('current', 'run-2')],
        )
        self.assertEqual(store.pointers['previous/current.json']['run_id'], 'run-1')
        self.assertEqual(store.pointers['current/current.json']['run_id'], 'run-2')


if __name__ == '__main__':
    unittest.main()
