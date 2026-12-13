# Health check: R2 batch contract

All keys are relative to `TECLOSYNC_S3_PREFIX`.

```
health/incoming/{batchId}.txt          one http(s) URL per line; blank lines and # comments ignored
health/incoming/{batchId}.meta.json    commit marker, written LAST (a .txt without it = upload in flight)
health/state/current.json              pointer: version, ledgerSha256, manifestSha256, updatedAt
health/state/previous.json             pointer to the prior version
health/state/versions/{runId}/ledger.json
health/state/versions/{runId}/manifest.json   PRIVATE: raw URLs
health/processed/{batchId}.{txt,meta.json}    after a successful --apply
health/rejected/{batchId}.{txt,meta.json}     hash/count/schema failures
health/reports/{runId}.json                   counts only
```

## Batch rules
- `batchId`: UTC timestamp plus a short random suffix, e.g. `20261213T180000Z-ab12`.
- Max 5,000 lines and 2 MB. Non-http(s) lines are counted as `badLines` and ignored.
- `meta.json`: `{"schema": 1, "batchId": "...", "count": N, "sha256": "<hex>"}`.
  - `sha256` is the lowercase hex digest of the raw `.txt` bytes.
  - `count` is the number of non-blank lines that do not start with `#`, including lines that are
    not valid http(s) URLs (so a plain line counter in H0 matches). `badLines` is a subset of it.
- Only a batch whose `.meta.json` exists and fails validation (missing `.txt`, bad schema, hash or
  count mismatch) is invalid: it is counted in `invalidBatches` and moved to `rejected/` on `--apply`.
  The run continues.
- A `.txt` with no `.meta.json` is an upload in flight. It is never moved or counted as invalid;
  it is reported as `uncommitted`. If a `.txt` remains after its meta was already archived (a crash
  mid-move), the next `--apply` deletes the leftover `.txt`.
- Writers upload `.txt` first and `.meta.json` last. Batches are immutable.

## Dry run vs apply
- Dry run (default): reads `incoming/` and `state/`, probes, prints a counts-only summary.
  Writes, moves and deletes nothing in R2.
- `--apply`: writes a new state version, switches `current.json` (previous.json keeps the old one),
  then moves `.meta.json` first and `.txt` second to `processed/` or `rejected/` (a crash can only
  leave an uncommitted `.txt`, never an orphan meta), then writes the report.
  If `current.json` changed during the run, nothing is written and the run exits 1 (`state_conflict`).
- Pruning keeps the 10 newest versions plus whatever `current.json` and `previous.json` point to.

## Cloudflare setup (manual)
Lifecycle rules, 14-day expiry. Arguments are `<bucket> [name] [prefix]` (the name is also `--id`).
Use your `TECLOSYNC_S3_PREFIX` in the prefix; if it is empty, drop `<PREFIX>/` (no leading slash).

```
npx wrangler r2 bucket lifecycle add <bucket> health-processed "<PREFIX>/health/processed/" --expire-days 14
npx wrangler r2 bucket lifecycle add <bucket> health-rejected  "<PREFIX>/health/rejected/"  --expire-days 14
```

Long-lived R2 API tokens are scoped to buckets, not prefixes, and an R2 bucket binding grants full
bucket access. If the intake is a Worker, "write-only" must be enforced in the Worker's route logic:
accept uploads only, only under `health/incoming/`, with no read or list route.

## Rollout
1. Run the workflow manually with `dry_run` = true on the first batch.
2. Run with `dry_run` = false (shadow mode: ledger fills, nothing is published).
3. Set repo variable `TECLOSYNC_HEALTH_APPLY` = `true` to let the 01:00 UTC schedule write state.
