from teclosync import progress
from teclosync.external_state import ExternalStateError, SnapshotStore
from teclosync.slim_release import copy_slim_release

# Only run folders directly below these slots may be deleted after promotion.
CLEANUP_SLOTS = frozenset({'releases', 'current', 'previous', 'staging'})


class StateRotator:
    """Promote immutable releases through current, previous, and archive prefixes."""

    CURRENT_POINTER = 'current/current.json'
    PREVIOUS_POINTER = 'previous/current.json'

    def __init__(self, store):
        self.store = store

    @staticmethod
    def _source_prefix(pointer):
        if not pointer or not pointer.get('manifest_key'):
            return None
        return pointer['manifest_key'].rsplit('/', 1)[0]

    def _relative_prefix(self, source_prefix):
        """Return `<slot>/<run_id>` relative to the store prefix, or raise.

        Pointers store absolute keys (`<store prefix>/releases/<run>/...`) while
        the store's delete_prefix expects a path relative to its own prefix.
        """
        base = str(getattr(self.store, 'prefix', '') or '').strip('/')
        value = str(source_prefix).strip('/')
        if base and value.startswith(base + '/'):
            value = value[len(base) + 1:]
        parts = value.split('/')
        if (
            len(parts) != 2
            or parts[0] not in CLEANUP_SLOTS
            or not parts[1]
            or parts[1] in {'.', '..'}
        ):
            raise ExternalStateError(f'unsafe_cleanup_prefix:{source_prefix}')
        return value

    def _copy_previous(self, pointer):
        """Copy the outgoing current release into the previous slot.

        Against the real R2 store the copy is slim: state database, catalogue and
        manifest only. Other stores (test doubles) keep the full copy_release call.
        """
        if isinstance(self.store, SnapshotStore):
            return copy_slim_release(self.store, pointer, 'previous')
        return self.store.copy_release(pointer, 'previous')

    def _restore_pointer(self, name, pointer):
        if pointer is None:
            self.store.delete_pointer(name)
        else:
            self.store.write_pointer(name, pointer)

    def _cleanup_superseded(self, pointers, live_pointers):
        errors = []
        cleaned = []
        protected = set()
        for pointer in live_pointers:
            source = self._source_prefix(pointer)
            if source:
                try:
                    protected.add(self._relative_prefix(source))
                except ExternalStateError as error:
                    errors.append(str(error))
        if errors:
            # Never delete anything when the live copies cannot be identified.
            return cleaned, errors

        seen = set()
        for pointer in pointers:
            source = self._source_prefix(pointer)
            if not source:
                continue
            try:
                relative = self._relative_prefix(source)
                if relative in protected or relative in seen:
                    continue
                seen.add(relative)
                deleted = self.store.delete_prefix(relative)
                if isinstance(deleted, int) and deleted == 0:
                    raise ExternalStateError(f'cleanup_deleted_nothing:{relative}')
                cleaned.append(relative)
                progress.log(
                    'retention_cleanup',
                    prefix=relative,
                    deleted=deleted if isinstance(deleted, int) else 'unknown',
                )
            except Exception as error:
                errors.append(f'{source}:{error}')
        return cleaned, errors

    def promote(self, new_release_pointer):
        if not isinstance(new_release_pointer, dict):
            raise ExternalStateError('new_release_pointer_missing')

        current_pointer = self.store.read_current_pointer()
        previous_pointer = self.store.read_previous_pointer()

        # Archive the previous-good release before replacing its protected slot.
        # The archive is slim (catalogue export, manifest, pointer); the full
        # copy with the state database stays in the previous slot.
        archived_pointer = None
        if previous_pointer:
            archived_pointer = self.store.archive_release(previous_pointer)
            self.store.write_pointer(
                f'archive/{archived_pointer["run_id"]}/pointer.json',
                archived_pointer,
            )

        # Prepare complete verified copies before changing either live pointer.
        next_previous_pointer = (
            self._copy_previous(current_pointer)
            if current_pointer
            else None
        )
        next_current_pointer = self.store.copy_release(new_release_pointer, 'current')

        try:
            if next_previous_pointer:
                self.store.write_pointer(self.PREVIOUS_POINTER, next_previous_pointer)
            else:
                self.store.delete_pointer(self.PREVIOUS_POINTER)
            self.store.write_pointer(self.CURRENT_POINTER, next_current_pointer)
        except Exception as publication_error:
            rollback_errors = []
            try:
                self._restore_pointer(self.CURRENT_POINTER, current_pointer)
            except Exception as error:
                rollback_errors.append(f'current:{error}')
            # A failed write/read-back may have committed remotely. Always
            # restore both slots, not only writes that returned successfully.
            try:
                self._restore_pointer(self.PREVIOUS_POINTER, previous_pointer)
            except Exception as error:
                rollback_errors.append(f'previous:{error}')
            if rollback_errors:
                raise ExternalStateError(
                    'release_promotion_failed_and_rollback_failed: '
                    f'{publication_error}; {"; ".join(rollback_errors)}'
                ) from publication_error
            raise

        # Once both pointers are verified, discard only the superseded source
        # copies. The protected current/previous/archive copies remain intact.
        cleaned, cleanup_errors = self._cleanup_superseded(
            (new_release_pointer, current_pointer, previous_pointer),
            (next_current_pointer, next_previous_pointer),
        )
        if cleanup_errors:
            progress.log(
                'retention_cleanup_errors',
                count=len(cleanup_errors),
                first=cleanup_errors[0][:200],
            )

        return {
            'current': next_current_pointer,
            'previous': next_previous_pointer,
            'archived': archived_pointer,
            'cleaned': cleaned,
            'cleanup_errors': cleanup_errors,
        }
