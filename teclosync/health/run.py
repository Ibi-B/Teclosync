from __future__ import annotations
import argparse, json, os, sys, time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from . import probe, state
from .batches import INCOMING, read_incoming
from .ledger import Ledger, key
from .safe import guarded

WORKERS = 6
SAFE_REASON_CODES = {
    "no_valid_url", "duplicate_in_batch", "already_tracked", "time_budget",
    "xtream_auth_failed", "fetch_failed", "invalid_content", "empty_playlist",
    "no_live_entries", "scan_limited", "sample_failed", "probe_error",
    "invalid_batch", "batch_not_found",
}


def _store(args):
    if args.local_dir:
        from .store import LocalStore
        return LocalStore(args.local_dir)
    from .r2 import HealthStore
    return HealthStore.from_env()


def _run_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-{os.environ.get('GITHUB_RUN_ID', 'local')}"


def _safe_count(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _safe_probe(value):
    """Normalize injected legacy boolean checkers and rich probe results."""
    if isinstance(value, dict):
        healthy = bool(value.get("healthy"))
        reason = value.get("reason_code")
        if reason not in SAFE_REASON_CODES:
            reason = None if healthy else "sample_failed"
        return {
            "healthy": healthy,
            "reasonCode": None if healthy else reason,
            "totalEntries": _safe_count(value.get("total_entries")),
            "channels": _safe_count(value.get("channels")),
            "vod": _safe_count(value.get("vod")),
        }
    healthy = bool(value)
    return {
        "healthy": healthy,
        "reasonCode": None if healthy else "sample_failed",
        "totalEntries": None,
        "channels": None,
        "vod": None,
    }


def _item_result(index, status, reason=None, probe_result=None):
    item = {
        "index": int(index),
        "status": status,
        "reasonCode": reason if reason in SAFE_REASON_CODES else None,
    }
    if status == "healthy" and probe_result:
        item.update({
            "totalEntries": probe_result["totalEntries"],
            "channels": probe_result["channels"],
            "vod": probe_result["vod"],
        })
    return item


def main(argv=None, checker=None, store=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="write state and move batches; default is dry run")
    ap.add_argument("--local-dir", help="use a local directory instead of R2")
    ap.add_argument("--max-seconds", type=float, default=2100)
    args = ap.parse_args(argv)
    check = checker or probe.playlist_report
    store = store or _store(args)
    now, run_id = datetime.now(timezone.utc), _run_id()

    ledger, manifest, pointer = state.load(store)
    valid, invalid, uncommitted = read_incoming(store)
    leftovers = [b for b in uncommitted if any(store.get(f"{d}/{b}.meta.json") is not None for d in ("processed", "rejected"))]
    pending_uploads = len(uncommitted) - len(leftovers)

    added = dupes = bad_lines = 0
    batch_items: dict[str, dict[int, dict]] = {}
    batch_refs: dict[str, tuple[str, int]] = {}
    seen_submission: set[str] = set()

    for batch in valid:
        bad_lines += batch.bad_lines
        batch_items[batch.batch_id] = {}
        for item in batch.items:
            if item.url is None:
                batch_items[batch.batch_id][item.source_index] = _item_result(
                    item.source_index, "invalid", "no_valid_url"
                )
                continue

            item_key = key(item.url)
            if item_key in seen_submission:
                dupes += 1
                batch_items[batch.batch_id][item.source_index] = _item_result(
                    item.source_index, "duplicate", "duplicate_in_batch"
                )
                continue
            seen_submission.add(item_key)

            if not ledger.add(item.url):
                dupes += 1
                batch_items[batch.batch_id][item.source_index] = _item_result(
                    item.source_index, "duplicate", "already_tracked"
                )
                continue

            manifest[item_key] = item.url
            added += 1
            batch_refs[item_key] = (batch.batch_id, item.source_index)
            # If the global time budget is reached before this key is checked,
            # the stable result remains deferred.
            batch_items[batch.batch_id][item.source_index] = _item_result(
                item.source_index, "deferred", "time_budget"
            )

    known = [k for k in manifest if k in ledger.entries]
    due = [k for k in known if ledger.due(k, now)]
    due.sort(key=lambda k: (ledger.entries[k].last_checked is not None, ledger.entries[k].last_checked or ""))
    backoff_skipped = len(known) - len(due)

    def one(item_key):
        try:
            return _safe_probe(check(manifest[item_key])), False
        except Exception:
            return {
                "healthy": False,
                "reasonCode": "probe_error",
                "totalEntries": None,
                "channels": None,
                "vod": None,
            }, True

    deadline = time.monotonic() + args.max_seconds
    results, errors, chunk = {}, 0, WORKERS * 4
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        for i in range(0, len(due), chunk):
            if time.monotonic() >= deadline:
                break
            part = due[i:i + chunk]
            for item_key, (result, err) in zip(part, ex.map(one, part)):
                results[item_key] = result
                errors += err

    for item_key, result in results.items():
        healthy = result["healthy"]
        ledger.record(item_key, healthy, now)
        reference = batch_refs.get(item_key)
        if reference:
            batch_id, source_index = reference
            batch_items[batch_id][source_index] = _item_result(
                source_index,
                "healthy" if healthy else "failed",
                result["reasonCode"],
                result if healthy else None,
            )

    purged = ledger.purge(now)
    for item_key in purged:
        manifest.pop(item_key, None)

    summary = {
        "runId": run_id, "batches": len(valid), "invalidBatches": len(invalid),
        "uncommitted": pending_uploads, "added": added, "skippedDuplicates": dupes,
        "badLines": bad_lines, "checked": len(results), "skipped": backoff_skipped,
        "deferred": len(due) - len(results),
        "ok": sum(result["healthy"] for result in results.values()),
        "failed": sum(not result["healthy"] for result in results.values()),
        "errors": errors, "purged": len(purged), "active": len(ledger.active_keys()),
        "dryRun": not args.apply,
    }

    batch_reports = []
    for batch in valid:
        items = [batch_items[batch.batch_id][source_index]
                 for source_index in sorted(batch_items[batch.batch_id])]
        batch_reports.append({
            "schema": 1,
            "batchId": batch.batch_id,
            "runId": run_id,
            "updatedAt": now.isoformat(),
            "batchStatus": "processed",
            "items": items,
        })
    for batch_id in invalid:
        batch_reports.append({
            "schema": 1,
            "batchId": batch_id,
            "runId": run_id,
            "updatedAt": now.isoformat(),
            "batchStatus": "invalid",
            "reasonCode": "invalid_batch",
            "items": [],
        })
    batch_reports.sort(key=lambda report: report["batchId"])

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

        # Detailed per-batch reports contain indexes, safe codes and counts only.
        # They are independent of the private manifest and never contain source URLs.
        for batch_report in batch_reports:
            store.put(
                f"reports/batches/{batch_report['batchId']}.json",
                json.dumps(batch_report, sort_keys=True).encode(),
            )
        # The fixed current pointer exposes only the latest aggregate counts report.
        # Dry runs never write state, per-batch reports, or either report pointer.
        store.put(f"reports/{run_id}.json", json.dumps(summary, sort_keys=True).encode())
        store.put("reports/current.json", json.dumps({
            "runId": run_id,
            "updatedAt": now.isoformat()
        }, sort_keys=True).encode())

    output = {**summary, "batchResults": batch_reports}
    print(json.dumps(output))
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("### Batch health results (source index is 1-based)\n\n")
            fh.write("Only indexes, statuses, safe reason codes and entry counts are included. Source URLs and credentials are omitted.\n\n")
            fh.write("```json\n" + json.dumps(output, indent=2) + "\n```\n")
    return 0


if __name__ == "__main__":
    sys.exit(guarded(main))
