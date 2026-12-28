# Health check rollout checklist

Contract details: docs/health-r2-contract.md.

## Cloudflare lifecycle rules
- [ ] Verify processed and rejected lifecycle rules expire after 14 days.
- [ ] Verify no lifecycle rule covers incoming/, state/ or reports/.

## First runs
- [ ] Upload a small test batch through the PWA. Include one ftp:// line (expect badLines 1).
- [ ] Submit a batch containing #EXTINF; the Worker should reject it before storage.
- [ ] Run health.yml manually with dry_run=true and reconcile checked = ok + failed; errors is a subset of failed; checked + skipped + deferred equals known URLs.
- [ ] Dry run on a roughly 500-URL batch.
- [ ] Run in shadow mode on several days and review failures and deferred counts before enabling scheduled apply.

## H0: playlist intake PWA
- [x] Intake Worker and PWA implemented on feat/h0-playlist-intake-pwa.
- [ ] Set Worker secret INTAKE_TOKEN and deploy manually from intake/worker.
- [ ] Verify authentication, one small upload and the counts-only report endpoint.
- [ ] Confirm R2 lifecycle rules do not expire incoming/, state/ or reports/.

## Later
- [ ] H2: publish-time filtering with active ledger keys only.
- [ ] Radsync: handled separately in Ibi-B/radsync.
