import unittest

from teclosync.retention import StateRotator


class PrefixedStore:
    """Mimics production: pointers hold absolute keys, delete_prefix takes relative paths."""

    prefix = 'telclosync/state'

    def __init__(self, delete_result=1):
        self.pointers = {}
        self.deleted_prefixes = []
        self.delete_result = delete_result

    def _absolute(self, relative):
        return f'{self.prefix}/{relative}'

    def read_current_pointer(self):
        return self.pointers.get('current/current.json')

    def read_previous_pointer(self):
        return self.pointers.get('previous/current.json')

    def copy_release(self, pointer, destination):
        run_id = pointer['run_id']
        return {
            **pointer,
            'manifest_key': self._absolute(f'{destination}/{run_id}/manifest.json'),
            'state_key': self._absolute(f'{destination}/{run_id}/teclo-sync.db.zst'),
        }

    def archive_release(self, pointer):
        run_id = pointer['run_id']
        return {
            'run_id': run_id,
            'manifest_key': self._absolute(f'archive/{run_id}/manifest.json'),
            'state_key': None,
        }

    def write_pointer(self, name, payload):
        self.pointers[name] = payload

    def delete_pointer(self, name):
        self.pointers.pop(name, None)

    def delete_prefix(self, prefix):
        self.deleted_prefixes.append(prefix)
        return self.delete_result


def release(store, run_id):
    return {
        'run_id': run_id,
        'manifest_key': store._absolute(f'releases/{run_id}/manifest.json'),
        'state_key': store._absolute(f'releases/{run_id}/teclo-sync.db.zst'),
        'state_sha256': 'a' * 64,
    }


class RetentionCleanupTests(unittest.TestCase):
    def test_absolute_pointer_keys_are_deleted_as_relative_prefixes(self):
        store = PrefixedStore()
        rotator = StateRotator(store)
        rotator.promote(release(store, 'run-1'))
        rotator.promote(release(store, 'run-2'))
        result = rotator.promote(release(store, 'run-3'))

        self.assertEqual(
            store.deleted_prefixes[-3:],
            ['releases/run-3', 'current/run-2', 'previous/run-1'],
        )
        self.assertEqual(result['cleaned'], ['releases/run-3', 'current/run-2', 'previous/run-1'])
        self.assertEqual(result['cleanup_errors'], [])

    def test_live_slots_are_never_deleted(self):
        store = PrefixedStore()
        rotator = StateRotator(store)
        for index in (1, 2, 3):
            rotator.promote(release(store, f'run-{index}'))
        self.assertNotIn('current/run-3', store.deleted_prefixes)
        self.assertNotIn('previous/run-2', store.deleted_prefixes)

    def test_repromoting_the_current_run_keeps_its_live_copy(self):
        store = PrefixedStore()
        rotator = StateRotator(store)
        rotator.promote(release(store, 'run-1'))
        store.deleted_prefixes.clear()
        rotator.promote(release(store, 'run-1'))
        self.assertNotIn('current/run-1', store.deleted_prefixes)

    def test_a_delete_that_removes_nothing_is_reported(self):
        store = PrefixedStore(delete_result=0)
        result = StateRotator(store).promote(release(store, 'run-1'))
        self.assertTrue(result['cleanup_errors'])
        self.assertIn('cleanup_deleted_nothing', result['cleanup_errors'][0])
        self.assertEqual(result['cleaned'], [])

    def test_unsafe_prefixes_are_refused(self):
        store = PrefixedStore()
        pointer = release(store, 'run-1')
        pointer['manifest_key'] = 'telclosync/state/archive/run-1/manifest.json'
        result = StateRotator(store).promote(pointer)
        self.assertEqual(store.deleted_prefixes, [])
        self.assertIn('unsafe_cleanup_prefix', result['cleanup_errors'][0])


if __name__ == '__main__':
    unittest.main()
