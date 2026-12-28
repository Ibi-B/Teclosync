# Teclosync playlist intake

H0 is an authenticated PWA and Cloudflare Worker for adding playlist-source URLs to the existing health queue.

## What it does

- Accepts pasted URL lists or .txt files (one source URL per line).
- Rejects M3U channel bodies (#EXTM3U, #EXTINF, etc.).
- Enforces 5,000 meaningful lines and 2 MB.
- Derives deterministic batch IDs from a client submission key plus the exact payload SHA-256.
- Writes incoming/{batchId}.txt first and incoming/{batchId}.meta.json last.
- Shows the latest applied, counts-only health report. It never returns raw playlist URLs, credentials, the private manifest or ledger.
- Keeps the bearer token in page memory only. It is not written to localStorage, sessionStorage, cookies or the service-worker cache.

The Worker has no arbitrary object read, list, delete, move or download endpoint. The only read operation is the fixed counts-only reports/current.json pointer and the report it names.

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

The PWA displays the latest applied health run. Dry runs remain non-mutating and appear in the GitHub Actions run summary, not in the R2 report pointer. Use the health.yml workflow link to start or inspect a health run. After an applied run, refresh the report in the PWA.

## Security notes

- The intake token is a Worker secret, not a repository variable or committed file.
- The Worker never logs submitted URLs or credentials.
- The report endpoint returns an allowlist of integer counters only.
- The status endpoint accepts no run ID or object key from the caller.
- The health prefix is checked against the production prefix before storage access.
- Do not use a production token in local development.
