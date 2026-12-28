from __future__ import annotations
import argparse, json, os, re, sys, time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from . import probe, state
from .batches import INCOMING, read_incoming
from .ledger import Ledger, key
from .safe import guarded

WORKERS = 6
DEFAULT_REUSE_HOURS = 12
SAFE_REASON_CODES = {
    "no_valid_url", "duplicate_in_batch", "already_tracked", "time_budget",
    "xtream_auth_failed", "fetch_failed", "invalid_content", "empty_playlist",
    "no_live_entries", "scan_limited", "sample_failed", "probe_error",
    "invalid_batch", "batch_not_found", "rate_limited",
}
_BATCH_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,120}$")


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
    """Normalize legacy boolean checkers and rich, safe probe reports."""
    if isinstance(value, dict):
        reason = value.get("reason_code")
        if reason not in SAFE_REASON_CODES:
            reason = None
        inconclusive = bool(value.get("inconclusive")) or reason == "rate_limited"
        healthy = bool(value.get("healthy")) and not inconclusive
        if not healthy and reason is None:
            reason = "sample_failed"
        return {
            "healthy": healthy,
            "inconclusive": inconclusive,
            "reasonCode": None if healthy else reason,
            "totalEntries": _safe_count(value.get("total_entries")),
            "channels": _safe_count(value.get("channels")),
            "vod": _safe_count(value.get("vod")),
            "sampledStreams": _safe_count(value.get("sampled_streams")),
            "samplePopulation": _safe_count(value.get("sample_population")),
            "samplePassed": _safe_count(value.get("sample_passed")),
            "sampleFailed": _safe_count(value.get("sample_failed")),
            "sampleInconclusive": _safe_count(value.get("sample_inconclusive")),
            "sampleRequired": _safe_count(value.get("sample_required")),
            "samplePopulationComplete": value.get("sample_population_complete") is True,
        }
    healthy = bool(value)
    return {
        "healthy": healthy,
        "inconclusive": False,
        "reasonCode": None if healthy else "sample_failed",
        "totalEntries": None,
        "channels": None,
        "vod": None,
        "sampledStreams": None,
        "samplePopulation": None,
        "samplePassed": None,
        "sampleFailed": None,
        "sampleInconclusive": None,
        "sampleRequired": None,
        "samplePopulationComplete": False,
    }


def _item_result(index, status, reason=None, probe_result=None, reused=False):
    item = {
        "index": int(index),
        "status": status,
        "reasonCode": reason if reason in SAFE_REASON_CODES else None,
    }
    if probe_result:
        if status == "healthy":
            item["totalEntries"] = probe_result.get("totalEntries")
            item["channels"] = probe_result.get("channels")
            item["vod"] = probe_result.get("vod")
        for output, source in (
            ("totalEntries", "totalEntries"),
            ("channels", "channels"),
            ("vod", "vod"),
            ("sampledStreams", "sampledStreams"),
            ("samplePopulation", "samplePopulation"),
            ("samplePassed", "samplePassed"),
            ("sampleFailed", "sampleFailed"),
            ("sampleInconclusive", "sampleInconclusive"),
            ("sampleRequired", "sampleRequired"),
        ):
            value = probe_result.get(source)
            if value is not None:
                item[output] = value
        if probe_result.get("inconclusive"):
            item["inconclusive"] = True
        item["samplePopulationComplete"] = probe_result.get("samplePopulationComplete") is True
    if reused:
        item["reused"] = True
    return item


def _update_saved_batch_report(store, batch_ref, item, run_id, now) -> bool:
    """Update an earlier applied batch after its deferred source is resolved."""
    if not isinstance(batch_ref, dict):
        return False
    batch_id = batch_ref.get("batchId")
    source_index = batch_ref.get("index")
    if not isinstance(batch_id, str) or not _BATCH_ID_RE.fullmatch(batch_id):
        return False
    if not isinstance(source_index, int) or isinstance(source_index, bool) or source_index < 1:
        return False
    path = f"reports/batches/{batch_id}.json"
    raw = store.get(path)
    if raw is None:
        return False
    try:
        report = json.loads(raw)
        if report.get("batchId") != batch_id or not isinstance(report.get("items"), list):
            return False
        found = False
        for index, old_item in enumerate(report["items"]):
            if isinstance(old_item, dict) and old_item.get("index") == source_index:
                report["items"][index] = item
                found = True
                break
        if not found:
            return False
        report["runId"] = run_id
        report["updatedAt"] = now.isoformat()
        store.put(path, json.dumps(report, sort_keys=True).encode())
        return True
    except (ValueError, TypeError, KeyError):
        return False


def main(argv=None, checker=None, store=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="write state and move batches; default is dry run")
    ap.add_argument("--local-dir", help="use a local directory instead of R2")
    ap.add_argument("--max-seconds", type=float, default=2100)
    ap.add_argument("--reuse-hours", type=float, default=DEFAULT_REUSE_HOURS)
    args = ap.parse_args(argv)
    if not (0 <= args.reuse_hours <= 168):
        ap.error("--reuse-hours must be between 0 and 168 (0 disables reuse)")
    reuse_age = timedelta(hours=args.reuse_hours)
    check = checker or probe.playlist_report
    store = store or _store(args)
    now, run_id = datetime.now(timezone.utc), _run_id()

    ledger, manifest, pointer = state.load(store)
    probe.restore_host_backoff(ledger.host_backoff)
    valid, invalid, uncommitted = read_incoming(store)
    leftovers = [b for b in uncommitted if any(store.get(f"{d}/{b}.meta.json") is not None for d in ("processed", "rejected"))]
    pending_uploads = len(uncommitted) - len(leftovers)

    # A batch reference is needed only while the batch's incoming files still exist
    # (crash recovery) or while its source has no definitive result yet. Once a
    # definitive result exists and the batch has left incoming, its report already
    # holds that result, so the reference is dropped and the report is not rewritten.
    incoming_ids = {b.batch_id for b in valid}
    cleared_refs = 0
    for entry in ledger.entries.values():
        ref = entry.batch_ref
        if ref and entry.last_result is not None and ref.get("batchId") not in incoming_ids:
            entry.batch_ref = None
            cleared_refs += 1

    added = dupes = bad_lines = 0
    batch_items: dict[str, dict[int, dict]] = {}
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
                cached = ledger.entries.get(item_key)
                reusable = bool(cached and ledger.reusable(item_key, now, reuse_age))
                batch_items[batch.batch_id][item.source_index] = _item_result(
                    item.source_index,
                    "duplicate",
                    "duplicate_in_batch",
                    cached.last_result if reusable else None,
                    reused=reusable,
                )
                continue
            seen_submission.add(item_key)

            if not ledger.add(item.url):
                cached = ledger.entries.get(item_key)
                same_batch_reference = bool(
                    cached
                    and cached.batch_ref
                    and cached.batch_ref.get("batchId") == batch.batch_id
                    and cached.batch_ref.get("index") == item.source_index
                )
                if same_batch_reference:
                    # Recovery after a crash between state commit and incoming-object move:
                    # reconstruct the same item, rather than relabelling it as a new duplicate.
                    cached_result = cached.last_result
                    if cached_result is None:
                        batch_items[batch.batch_id][item.source_index] = _item_result(
                            item.source_index, "deferred", "time_budget"
                        )
                    else:
                        status = "healthy" if cached_result.get("healthy") else "failed"
                        batch_items[batch.batch_id][item.source_index] = _item_result(
                            item.source_index,
                            status,
                            cached_result.get("reasonCode"),
                            cached_result,
                            reused=bool(status == "healthy" and ledger.reusable(item_key, now, reuse_age)),
                        )
                    continue

                dupes += 1
                reusable = bool(cached and ledger.reusable(item_key, now, reuse_age))
                batch_items[batch.batch_id][item.source_index] = _item_result(
                    item.source_index,
                    "duplicate",
                    "already_tracked",
                    cached.last_result if reusable else None,
                    reused=reusable,
                )
                continue

            manifest[item_key] = item.url
            ledger.set_batch_ref(item_key, batch.batch_id, item.source_index)
            added += 1
            batch_items[batch.batch_id][item.source_index] = _item_result(
                item.source_index, "deferred", "time_budget"
            )

    known = [k for k in manifest if k in ledger.entries]
    reused_keys = [k for k in known if ledger.reusable(k, now, reuse_age)]
    due = [k for k in known if ledger.due(k, now, reuse_age)]
    due.sort(key=lambda k: (ledger.entries[k].last_checked is not None, ledger.entries[k].last_checked or ""))
    backoff_skipped = len(known) - len(due)

    def one(item_key):
        try:
            result = _safe_probe(check(manifest[item_key]))
            return result, False
        except probe.HostRateLimited:
            return _safe_probe({
                "healthy": False,
                "inconclusive": True,
                "reason_code": "rate_limited",
            }), False
        except Exception:
            return _safe_probe({
                "healthy": False,
                "reason_code": "probe_error",
            }), True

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
        entry = ledger.entries[item_key]
        batch_ref = entry.batch_ref
        if result["inconclusive"]:
            result_item = _item_result(
                batch_ref.get("index") if batch_ref else 0,
                "deferred",
                result["reasonCode"] or "rate_limited",
                result,
            ) if batch_ref else None
            if batch_ref and batch_ref.get("batchId") in batch_items:
                batch_items[batch_ref["batchId"]][batch_ref["index"]] = result_item
            elif batch_ref and args.apply:
                # A deferred result may belong to a batch processed in an earlier run.
                # The reference stays: this source still has no definitive result.
                _update_saved_batch_report(store, batch_ref, result_item, run_id, now)
            continue

        ledger.record(item_key, result["healthy"], now, result)
        if batch_ref:
            result_item = _item_result(
                batch_ref["index"],
                "healthy" if result["healthy"] else "failed",
                result["reasonCode"],
                result,
            )
            if batch_ref["batchId"] in batch_items:
                # Processed in this run: keep the reference until the batch has left
                # incoming, so an interrupted run can be replayed; the next run drops it.
                batch_items[batch_ref["batchId"]][batch_ref["index"]] = result_item
            elif args.apply:
                # The batch was processed earlier: write the definitive result into its
                # report once, then drop the reference so later checks leave it alone.
                _update_saved_batch_report(store, batch_ref, result_item, run_id, now)
                ledger.clear_batch_ref(item_key)

    ledger.host_backoff = probe.host_backoff_snapshot()
    purged = ledger.purge(now)
    for item_key in purged:
        manifest.pop(item_key, None)

    inconclusive = sum(result["inconclusive"] for result in results.values())
    rate_limited = sum(result["reasonCode"] == "rate_limited" for result in results.values())
    summary = {
        "runId": run_id, "batches": len(valid), "invalidBatches": len(invalid),
        "uncommitted": pending_uploads, "added": added, "skippedDuplicates": dupes,
        "badLines": bad_lines, "checked": len(results), "skipped": backoff_skipped,
        "deferred": len(due) - len(results) + inconclusive,
        "ok": sum(result["healthy"] for result in results.values()),
        "failed": sum(not result["healthy"] and not result["inconclusive"] for result in results.values()),
        "errors": errors, "purged": len(purged), "active": len(ledger.active_keys()),
        "reused": len(reused_keys), "inconclusive": inconclusive, "rateLimited": rate_limited,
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
        # Batch references stay attached to their ledger entry until the source has a
        # definitive result and its batch has left incoming; this also makes a crash
        # between state commit and incoming-object move idempotent.
        for batch_report in batch_reports:
            store.put(
                f"reports/batches/{batch_report['batchId']}.json",
                json.dumps(batch_report, sort_keys=True).encode(),
            )
        if valid or invalid or results or purged or cleared_refs:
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
            fh.write("Only indexes, statuses, safe reason codes, sample counts and entry counts are included. Source URLs and credentials are omitted.\n\n")
            fh.write("```json\n" + json.dumps(output, indent=2) + "\n```\n")
    return 0


if __name__ == "__main__":
    sys.exit(guarded(main))
