# Teclosync playlist operations GUI

H0 is an authenticated PWA and Cloudflare Worker for adding playlist-source URL lists to the existing health queue. The v1 GUI is intentionally limited to four views: Overview, Add Playlists, Health Monitor and Import History.

## GUI

- **Overview:** shows latest counts-only health counters and published Teclosync playlist outputs.
- **Add Playlists:** accepts pasted URL lists or .txt files (one source URL per line), with a redacted validation preview.
- **Health Monitor:** reads the latest applied counts-only health report.
- **Import History:** shows successful batch receipts stored locally in the current browser. It records only batch IDs, timestamps, line counts and a short payload hash; no URL list, credentials or intake token is persisted.

The Overview reads the public teclosync-public/iptv/catalogue.json index directly from the browser. Output links are constructed only from each index row's validated releaseId, id and path. The GUI never uses the private health manifest to discover or construct published output links. A Copy control writes the validated published output URL using the browser clipboard API.

## Worker and storage contract

- POST /api/batches is the only write endpoint. It writes only telclosync/health/incoming/{batchId}.txt and then {batchId}.meta.json.
- The Worker receives the submitted batch so it can enforce byte/line constraints, reject M3U channel bodies, hash the exact payload and write the incoming objects. It does not parse source URLs for display, return them to the client, or expose a read route for incoming objects.
- GET /api/health/latest reads only the fixed reports/current.json pointer and the report object named by that pointer. Its response is an allowlist of numeric counters and report metadata.
- There is no catalogue, private-manifest, ledger, incoming-read, source-management, live-state read/write, delete, move, list or arbitrary object-key endpoint.
- The Worker does not read the public catalogue index. Public output discovery is a browser-side request to the published index.
- No Worker endpoint mutates the live health manifest or ledger. Existing health workflow behavior is unchanged.

## Intake limits and privacy

- Rejects M3U channel bodies (#EXTM3U, #EXTINF, etc.).
- Enforces 5,000 meaningful lines and 2 MB.
- Derives deterministic batch IDs from a client submission key plus the exact payload SHA-256.
- Writes incoming/{batchId}.txt first and incoming/{batchId}.meta.json last.
- Keeps the bearer token in page memory only. It is not written to localStorage, sessionStorage, cookies or the service-worker cache.
- Import History persists only accepted receipt metadata locally in the browser. The service worker does not cache API requests or the cross-origin public catalogue index.

## Local checks

Requirements: Node.js 20+.

    cd intake/worker
    npm test

## Configure and deploy

1. Confirm the R2 bucket is telclosync-state-store and the health prefix is telclosync/health.
2. Install Wrangler and authenticate to the intended Cloudflare account.
3. Set a high-entropy private token (at least 24 characters):

       npx wrangler secret put INTAKE_TOKEN

4. Review wrangler.toml, especially the bucket name and prefix.
5. Deploy manually:

       npx wrangler deploy

6. Open the Worker workers.dev URL, enter the token and connect. Repository tests do not deploy or mutate R2.

The Worker needs an R2 binding to the health bucket. R2 bindings are bucket-scoped rather than prefix-scoped, so route restrictions in src/worker.js are essential. Do not add a generic object-key endpoint or log request bodies.

## Health report semantics

The PWA displays the latest applied health run. Dry runs remain non-mutating and appear in the GitHub Actions run summary, not in the R2 report pointer. Use the health workflow link to start or inspect a health run. After an applied run, refresh the report in the PWA.

## Phase boundary

V1 intentionally does not edit, disable, delete or otherwise manage existing sources. Those controls belong in a separate Phase 2 design and PR, with a different authorization and state-mutation review.
