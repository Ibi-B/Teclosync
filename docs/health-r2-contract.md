# Health check: R2 batch contract

All keys are relative to the health prefix: `TECLOSYNC_HEALTH_PREFIX`, default `telclosync/health`
(empty or whitespace falls back to the default; it can never be the bucket root). It is a sibling of the
production prefix `telclosync/state`, not inside it, so production audit and cleanup scripts never see it.
The store refuses a health prefix that equals, contains or sits inside `TECLOSYNC_S3_PREFIX`.

```
incoming/{batchId}.txt          http(s) URLs, one or more per line (plain, [url](url) or <url>); blank lines and # comments ignored
incoming/{batchId}.meta.json    commit marker, written LAST (a .txt without it = upload in flight)
state/current.json              pointer: version, ledgerSha256, manifestSha256, updatedAt
state/previous.json             pointer to the prior version
state/versions/{runId}/ledger.json
state/versions/{runId}/manifest.json   PRIVATE: raw URLs
processed/{batchId}.{txt,meta.json}    after a successful --apply
rejected/{batchId}.{txt,meta.json}     invalid batches
reports/{runId}.json                   counts only
reports/current.json                  pointer to latest applied counts-only report
```

With the default prefix, the full object key of a new batch is `telclosync/health/incoming/{batchId}.txt`.

## Batch rules
- `batchId`: deterministic hash of the client submission key plus the payload SHA-256. Retries of the same submission resolve to the same batch ID.
- Max 5,000 lines and 2 MB.
- URL extraction: every `http://` or `https://` URL found in a line is used, so plain URLs, Markdown links
  `[url](url)` or `[text](url)`, `<url>`, quoted URLs and several URLs on one line all work. Trailing
  `.,;:!?` is dropped, repeats within a line are ignored, and other schemes (`ftp://` ...) are never used.
  A line with no usable URL is counted as one `badLines` and ignored.
- Lines are stripped of whitespace and any UTF-8 BOM before checks. Other `#` lines are comments, but a batch
  containing a line that starts with `#EXT` (case-insensitive: `#EXTM3U`, `#EXTINF`, ...) is an M3U playlist
  body, not a list of playlist URLs. It is invalid (`playlist_body`) so channel links are never ingested as playlists.
- `meta.json`: `{"schema": 1, "batchId": "...", "count": N, "sha256": "<hex>"}`.
  - `sha256` is the lowercase hex digest of the raw `.txt` bytes.
  - `count` is the number of non-blank lines that do not start with `#`, including lines without a usable
    URL (so a plain line counter in H0 matches). It counts lines, not URLs. `badLines` is a subset of it.
- Only a batch whose `.meta.json` exists and fails validation (missing `.txt`, bad schema, hash or
  count mismatch, playlist body) is invalid: it is counted in `invalidBatches` and moved to `rejected/` on `--apply`.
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
  leave an uncommitted `.txt`, never an orphan meta), then writes `reports/{runId}.json` and finally `reports/current.json`, even when no state change was needed.
  If `current.json` changed during the run, nothing is written and the run exits 1 (`state_conflict`).
- Pruning keeps the 10 newest versions plus whatever `current.json` and `previous.json` point to.

## Cloudflare setup (manual)
Lifecycle rules, 14-day expiry. Arguments are `<bucket> [name] [prefix]` (the name is also `--id`).
With the default health prefix:

```
npx wrangler r2 bucket lifecycle add <bucket> health-processed "telclosync/health/processed/" --expire-days 14
npx wrangler r2 bucket lifecycle add <bucket> health-rejected  "telclosync/health/rejected/"  --expire-days 14
```

The intake Worker uses the existing bucket binding and a secret named `INTAKE_TOKEN`. R2 bindings are bucket-scoped, not prefix-scoped, so route restrictions are enforced in Worker code. The upload route writes only the two fixed incoming keys; it has no arbitrary read, list, delete, move or download route. A separate fixed status route reads only `reports/current.json` and the report it names, then returns an allowlist of numeric counters. It never returns the private manifest, ledger or raw URLs. The Worker applies the same health-prefix isolation rule as `HealthStore`; the prefix defaults to `telclosync/health`.

## Rollout
1. Run the workflow manually with `dry_run` = true on the first batch.
2. Run with `dry_run` = false (shadow mode: ledger fills, nothing is published).
3. Set repo variable `TECLOSYNC_HEALTH_APPLY` = `true` to let the 01:00 UTC schedule write state.


## H0 intake PWA

The private PWA and Worker are implemented in `intake/worker`. It accepts pasted URL lists and .txt files, rejects M3U channel bodies, writes the text object before the metadata commit marker, and displays the latest applied counts-only report. See `intake/README.md` for local tests and manual deployment steps. Deployment remains separate from repository validation.


## Health verification, sampling and rate limits

- Health checks are playlist-level verification. The worker does not probe every stream URL in a multi-million-entry catalogue.
- A playlist scan identifies the eligible live and unclassified stream population, then reservoir-samples at most 10 candidate stream URLs. Each selected sample is checked; the check does not stop early after meeting the success threshold.
- Reports state the exact sample size and population, for example "sampled 10 of 240 eligible streams". When the playlist scan was incomplete, the population is explicitly labelled as a lower bound ("at least N observed").
- Per-host request starts, including redirect destinations, are spaced by `TECLOSYNC_HEALTH_HOST_INTERVAL_SECONDS` (default 1 second); same-host keys ignore URL user-info and normalize default HTTP(S) ports. The existing per-host concurrency semaphore is retained. A worker waits inline for at most `TECLOSYNC_HEALTH_HOST_MAX_INLINE_WAIT_SECONDS` (default 10 seconds); longer cooldowns are returned as inconclusive and resumed in a later run. HTTP 429 responses use `Retry-After` when available (bounded to 15 minutes), otherwise a 60-second default backoff.
- A rate-limited playlist or stream probe is inconclusive, not a failed source. It remains pending for a later health run and does not increment the source's failure/quarantine counter.
- A successful result is reusable for 12 hours by default. The health CLI accepts `--reuse-hours` (0–168) so the cache window can be tuned per run. Reused results are labelled in batch reports and included in aggregate counters.
- When a result is deferred by the job time budget or rate limiting, the ledger retains a reference to the original batch/index. A later applied run updates that original batch report when the source reaches a definitive result.
