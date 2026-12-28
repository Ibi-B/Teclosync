# Health check: R2 batch contract

All keys are relative to the health prefix: TECLOSYNC_HEALTH_PREFIX, default telclosync/health
(empty or whitespace falls back to the default; it can never be the bucket root). It is a sibling of the
production prefix telclosync/state, not inside it, so production audit and cleanup scripts never see it.
The store refuses a health prefix that equals, contains or sits inside TECLOSYNC_S3_PREFIX.

    incoming/{batchId}.txt          http(s) URLs, one or more per line; blank lines and # comments ignored
    incoming/{batchId}.meta.json    commit marker, written LAST
    state/current.json              pointer: version, ledgerSha256, manifestSha256, updatedAt
    state/previous.json              pointer to the prior version
    state/versions/{runId}/ledger.json
    state/versions/{runId}/manifest.json   PRIVATE: raw URLs
    processed/{batchId}.{txt,meta.json}    after a successful --apply
    rejected/{batchId}.{txt,meta.json}     invalid batches
    reports/{runId}.json                   counts only
    reports/current.json                  pointer to latest applied counts-only report

With the default prefix, a new batch is written under telclosync/health/incoming/.

## Batch rules
- batchId is deterministic: the intake Worker hashes the client submission key plus the SHA-256 of the exact payload bytes. Retrying the same submission uses the same object keys; a new submission key creates a new batch even if the payload is identical.
- Maximum 5,000 meaningful lines and 2 MB.
- URL extraction accepts http and https URLs in plain text, Markdown links, angle brackets, quoted text and multiple URLs per line. Trailing punctuation is removed. Other schemes such as ftp are ignored and counted as badLines.
- Lines are stripped of whitespace and UTF-8 BOM before checks. Comment lines beginning with # are ignored, but any line beginning with #EXT (case-insensitive) marks an M3U channel body. Such a batch is invalid so channel streams are never ingested as playlist sources.
- Metadata is schema 1 with batchId, count and SHA-256 of the raw .txt bytes. Count is the number of non-blank, non-comment lines, including malformed URL lines.
- A batch whose metadata marker exists but fails validation is invalid and moved to rejected on apply. A .txt without its metadata marker is an upload in flight and is reported as uncommitted.

## Dry run vs apply
- Dry run reads incoming and state, probes, and prints a counts-only summary. It writes, moves and deletes nothing in R2.
- Apply writes a new state version when state changes, then moves metadata before text to processed or rejected. It writes reports/{runId}.json and finally reports/current.json, even when no state change was needed.
- If the health state pointer changes during the run, the operation exits with state_conflict before moving batches.
- State pruning keeps the 10 newest versions plus current and previous.

## Intake Worker and PWA
The PWA accepts pasted URL lists or .txt files, not M3U channel bodies. The bearer token is held in page memory only.
POST /api/batches writes the two fixed incoming keys in commit order. There is no arbitrary object-key, list, delete, move or download endpoint.
GET /api/health/latest reads exactly reports/current.json and the report named by that pointer. It returns an allowlist of numeric counters, never raw URLs, credentials, ledger data or the private manifest. The route takes no object key or run ID from the caller.
R2 bindings are bucket-scoped rather than prefix-scoped, so route-level access restrictions are essential. The health prefix must never overlap the production prefix.

## Cloudflare setup
Use the existing telclosync-state-store bucket and a Worker secret named INTAKE_TOKEN. Do not commit the token or put it in a repository variable. The Worker also requires the HEALTH_BUCKET R2 binding. Deployment is a separate manual operation; tests do not deploy or mutate R2.

## Rollout
1. Run the workflow manually with dry_run=true on a small batch.
2. Run with dry_run=false (shadow mode) manually and inspect the Actions summary.
3. Enable scheduled apply only after the health results have been reviewed.
