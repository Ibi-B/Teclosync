# Teclosync

Teclosync maintains source registries, playlist exports and a private playlist health ledger.

## Playlist intake

The private playlist intake PWA and its Cloudflare Worker live in intake/README.md. It submits URL batches to the existing health queue and displays the latest counts-only applied health report.

## Health pipeline

See docs/health-r2-contract.md for the batch, state, report and privacy contracts.
