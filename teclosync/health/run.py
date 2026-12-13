from __future__ import annotations
import argparse, json, sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from . import probe
from .ledger import Ledger, key

WORKERS = 6


def _load(path: Path, default):
    return json.loads(path.read_text()) if path.exists() else default


def main(argv=None, checker=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ledger", default="state/health/ledger.json")
    ap.add_argument("--manifest", default="state/health/manifest.private.json")
    ap.add_argument("--batch")
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args(argv)
    check = checker or probe.playlist_ok

    ledger = Ledger(_load(Path(a.ledger), None))
    manifest: dict[str, str] = _load(Path(a.manifest), {})
    now = datetime.now(timezone.utc)

    added = skipped = 0
    if a.batch:
        for line in Path(a.batch).read_text().splitlines():
            if line.strip():
                if ledger.add(line):
                    manifest[key(line)] = line.strip()
                    added += 1
                else:
                    skipped += 1

    known = [k for k in manifest if k in ledger.entries]
    due = [k for k in known if ledger.due(k, now)]
    backoff_skipped = len(known) - len(due)
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        results = dict(zip(due, ex.map(lambda k: bool(check(manifest[k])), due)))
    for k, ok in results.items():
        ledger.record(k, ok, now)
    purged = ledger.purge(now)
    for k in purged:
        manifest.pop(k, None)

    print(json.dumps({"added": added, "skippedDuplicates": skipped, "checked": len(due), "skipped": backoff_skipped,
                      "ok": sum(results.values()), "failed": len(due) - sum(results.values()),
                      "purged": len(purged), "active": len(ledger.active_keys()),
                      "dryRun": not a.apply}))
    if a.apply:
        for path, text in ((Path(a.ledger), ledger.to_json()), (Path(a.manifest), json.dumps(manifest))):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
