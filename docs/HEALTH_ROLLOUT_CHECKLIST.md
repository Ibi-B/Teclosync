# Health check rollout checklist

Open follow-ups after H1/H1b merged (PR #3 squash `f807f6b`, PR #5 squash `faa487d`). Tick each box when done. Contract details: `docs/health-r2-contract.md`.

## Cleanup: delete merged and superseded branches

Do not forget this. The GitHub connector used for these PRs cannot delete branches, so delete them by hand in the GitHub branch list or with `git push origin --delete <name>`.

- [ ] `feat/h1-health-ledger` (PR #3, merged)
- [ ] `feat/h1b-r2-workflow` (PR #4, closed and superseded by #5)
- [ ] `feat/h1b-r2-workflow-v2` (PR #5, merged)

## Cloudflare lifecycle rules (14-day expiry)

Use the bucket name from the `TECLOSYNC_S3_BUCKET` repo variable. Prefixes assume the default `TECLOSYNC_HEALTH_PREFIX` (`telclosync/health`). Arguments are positional: `<BUCKET> [NAME] [PREFIX]`.

- [ ] Add the processed rule:
  `npx wrangler r2 bucket lifecycle add <BUCKET> teclosync-health-processed-14-days "telclosync/health/processed/" --expire-days 14`
- [ ] Add the rejected rule:
  `npx wrangler r2 bucket lifecycle add <BUCKET> teclosync-health-rejected-14-days "telclosync/health/rejected/" --expire-days 14`
- [ ] Read back: `npx wrangler r2 bucket lifecycle list <BUCKET>` shows both new rules plus the existing `teclosync-archive-30-days` and `Default Multipart Abort Rule`, and no rule covers `telclosync/health/incoming/`, `telclosync/health/state/` or `telclosync/health/reports/`.

## First runs

- [ ] Upload a small test batch to `telclosync/health/incoming/`: `.txt` first, `.meta.json` last. Include one `ftp://` line (expect `badLines` 1). Add a second batch containing an `#EXTINF` line (expect `invalidBatches` 1).
- [ ] Run `health.yml` manually with `dry_run: true`; reconcile the counts-only summary (`checked` = `ok` + `failed`; `errors` is a subset of `failed`; `checked` + `skipped` + `deferred` = known URLs). No raw URLs or credentials in the logs.
- [ ] Dry run on a ~500-URL batch.
- [ ] Run with `dry_run: false` (shadow mode) manually on at least three different days; watch `failed`, `errors`, quarantined counts and `uncommitted`.
- [ ] Only then set repo variable `TECLOSYNC_HEALTH_APPLY=true` for the 01:00 UTC schedule.

## Known gap

- A `.txt` whose upload was abandoned before its `.meta.json` was written is never expired automatically; it stays in `incoming/` and is reported as `uncommitted`. Remove it by hand, or add a long expiry rule (for example 30 days) on `telclosync/health/incoming/` if it becomes a problem.

## Later slices

- [x] H0: intake Worker + PWA implemented on `feat/h0-playlist-intake-pwa`.
- [ ] Set Worker secret `INTAKE_TOKEN` and deploy manually from `intake/worker`.
- [ ] Verify authentication, a small upload, and the counts-only report endpoint.
- [ ] Confirm R2 lifecycle rules do not expire `incoming/`, `state/` or `reports/`.
- [ ] H2: publish-time filtering with active ledger keys only.
- [ ] Radsync: handled separately in `Ibi-B/radsync`.
