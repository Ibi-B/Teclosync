from __future__ import annotations
import argparse, json, os, sys, time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from . import probe, state
from .batches import INCOMING, read_incoming
from .ledger import Ledger, key
from .safe import guarded

WORKERS = 6


def _store(args):
    if args.local_dir:
        from .store import LocalStore
        return LocalStore(args.local_dir)
    from .r2 import HealthStore
    return HealthStore.from_env()


def _run_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-{os.environ.get('GITHUB_RUN_ID', 'local')}"


def main(argv=None, checker=None, store=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="write state and move batches; default is dry run")
    ap.add_argument("--local-dir", help="use a local directory instead of R2")
    ap.add_argument("--max-seconds", type=float, default=2100)
    args = ap.parse_args(argv)
    check = checker or probe.playlist_ok
    store = store or _store(args)
    now, run_id = datetime.now(timezone.utc), _run_id()

    ledger, manifest, pointer = state.load(store)
    valid, invalid, uncommitted = read_incoming(store)
    leftovers = [b for b in uncommitted if any(store.get(f"{d}/{b}.meta.json") is not None for d in ("processed", "rejected"))]
    pending_uploads = len(uncommitted) - len(leftovers)

    added = dupes = bad_lines = 0
    for batch in valid:
        bad_lines += batch.bad_lines
        for url in batch.urls:
            if ledger.add(url):
                manifest[key(url)] = url
                added += 1
            else:
                dupes += 1

    known = [k for k in manifest if k in ledger.entries]
    due = [k for k in known if ledger.due(k, now)]
    due.sort(key=lambda k: (ledger.entries[k].last_checked is not None, ledger.entries[k].last_checked or ""))
    backoff_skipped = len(known) - len(due)

    def one(k):
        try:
            return bool(check(manifest[k])), False
        except Exception:
            return False, True

    deadline = time.monotonic() + args.max_seconds
    results, errors, chunk = {}, 0, WORKERS * 4
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        for i in range(0, len(due), chunk):
            if time.monotonic() >= deadline:
                break
            part = due[i:i + chunk]
            for k, (ok, err) in zip(part, ex.map(one, part)):
                results[k] = ok
                errors += err
    for k, ok in results.items():
        ledger.record(k, ok, now)
    purged = ledger.purge(now)
    for k in purged:
        manifest.pop(k, None)

    summary = {"runId": run_id, "batches": len(valid), "invalidBatches": len(invalid), "uncommitted": pending_uploads, "added": added,
               "skippedDuplicates": dupes, "badLines": bad_lines, "checked": len(results),
               "skipped": backoff_skipped, "deferred": len(due) - len(results),
               "ok": sum(results.values()), "failed": len(results) - sum(results.values()), "errors": errors,
               "purged": len(purged), "active": len(ledger.active_keys()), "dryRun": not args.apply}

    if args.apply:
        if valid or invalid or results or purged:
            try:
                state.save(store, ledger, manifest, run_id, pointer)
            except state.StateConflict:
                print(json.dumps({**summary, "error": "state_conflict"}))
                return 1
            # meta first: a crash can then only leave an uncommitted .txt, never an orphan meta.
            for bid, dest in [(b.batch_id, "processed") for b in valid] + [(b, "rejected") for b in invalid]:
                store.move(f"{INCOMING}/{bid}.meta.json", f"{dest}/{bid}.meta.json")
                store.move(f"{INCOMING}/{bid}.txt", f"{dest}/{bid}.txt")
        for bid in leftovers:
            store.delete(f"{INCOMING}/{bid}.txt")
        # A fixed pointer lets the private PWA show the latest counts-only applied report.
        # It is written after the report; dry runs never write either object.
        store.put(f"reports/{run_id}.json", json.dumps(summary, sort_keys=True).encode())
        store.put("reports/current.json", json.dumps({
            "runId": run_id,
            "updatedAt": now.isoformat()
        }, sort_keys=True).encode())

    print(json.dumps(summary))
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("```json\n" + json.dumps(summary, indent=2) + "\n```\n")
    return 0


if __name__ == "__main__":
    sys.exit(guarded(main))
