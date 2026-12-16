from __future__ import annotations
import hashlib, json
from datetime import datetime, timezone
from .ledger import Ledger

STATE = "state"
KEEP_VERSIONS = 10


class StateError(Exception):
    pass


class StateConflict(StateError):
    pass


def _sha(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _json(payload):
    return None if payload is None else json.loads(payload)


def load(store):
    pointer = _json(store.get(f"{STATE}/current.json"))
    if pointer is None:
        return Ledger(), {}, None
    base = f"{STATE}/versions/{pointer['version']}"
    ledger_raw, manifest_raw = store.get(f"{base}/ledger.json"), store.get(f"{base}/manifest.json")
    if ledger_raw is None or manifest_raw is None:
        raise StateError("state_version_missing")
    if _sha(ledger_raw) != pointer["ledgerSha256"] or _sha(manifest_raw) != pointer["manifestSha256"]:
        raise StateError("state_hash_mismatch")
    return Ledger(json.loads(ledger_raw)), json.loads(manifest_raw), pointer


def save(store, ledger: Ledger, manifest: dict, run_id: str, loaded_pointer, keep: int = KEEP_VERSIONS) -> dict:
    current = _json(store.get(f"{STATE}/current.json"))
    if (current or {}).get("version") != (loaded_pointer or {}).get("version"):
        raise StateConflict("state_conflict")
    ledger_raw = ledger.to_json().encode()
    manifest_raw = json.dumps(manifest, sort_keys=True).encode()
    base = f"{STATE}/versions/{run_id}"
    store.put(f"{base}/ledger.json", ledger_raw)
    store.put(f"{base}/manifest.json", manifest_raw)
    pointer = {"version": run_id, "ledgerSha256": _sha(ledger_raw), "manifestSha256": _sha(manifest_raw),
               "updatedAt": datetime.now(timezone.utc).isoformat()}
    if current:
        store.put(f"{STATE}/previous.json", json.dumps(current, sort_keys=True).encode())
    store.put(f"{STATE}/current.json", json.dumps(pointer, sort_keys=True).encode())
    prune(store, keep)
    return pointer


def prune(store, keep: int = KEEP_VERSIONS) -> int:
    pinned = set()
    for name in ("current", "previous"):
        pointer = _json(store.get(f"{STATE}/{name}.json"))
        if pointer is None and name == "current":
            return 0
        if pointer:
            pinned.add(pointer["version"])
    keys = store.list_keys(f"{STATE}/versions")
    root = f"{STATE}/versions/"
    version_of = lambda k: k[len(root):].split("/")[0]
    versions = sorted({version_of(k) for k in keys}, reverse=True)
    protected = set(versions[:keep]) | pinned
    doomed = [k for k in keys if version_of(k) not in protected]
    for k in doomed:
        store.delete(k)
    return len(doomed)
