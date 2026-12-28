# Teclosync playlist operations GUI

H0 is an authenticated PWA and Cloudflare Worker for adding playlist-source URL lists to the existing health queue. The v1 GUI is intentionally limited to four views: Overview, Add Playlists, Health Monitor and Import History.

## GUI

- **Overview:** shows latest counts-only health counters and published Teclosync playlist outputs.
- **Add Playlists:** accepts pasted URL lists or .txt files, shows a chunk plan, preserves stable 1-based source indexes across chunks, and uploads each bounded chunk directly from the browser to R2.
- **Health Monitor:** reads the latest applied counts-only health report.
- **Import History:** shows successful chunk receipts stored locally in the current browser, with original index ranges, and offers per-chunk indexed health results after an applied health run.

The Overview reads the public teclosync-public/iptv/catalogue.json index directly from the browser. Output links are constructed only from each index row's validated releaseId, id and path. The GUI never uses the private health manifest to discover or construct published output links. A Copy control writes the validated published output URL using navigator.clipboard.writeText() and briefly displays Copied.

## Raw URL privacy and upload architecture

Raw upstream source URLs are never sent to the Worker.

1. The browser validates and previews the selected text locally. Each extracted URL gets a stable 1-based index. Invalid meaningful lines reserve an index; duplicates keep their own index; multiple URLs on one line get consecutive indexes.
2. The browser reads the authenticated Worker's intake capabilities and creates sequential chunks. Each chunk is limited to 1,750,000 bytes, 4,500 meaningful lines and 9,000 indexed entries. A submission is limited to 32 MiB and 18 chunks. These limits are visible in the preview; an over-budget submission is not truncated and must be split explicitly.
3. The browser computes SHA-256, byte length and meaningful-line count per chunk. Every chunk also carries its submission group, chunk position and original 1-based starting index.
4. The authenticated Worker receives only metadata and validates the per-chunk safety envelope. It does not receive source URLs or file content.
5. The Worker returns a five-minute presigned PUT URL for exactly one generated object under telclosync/health/incoming/{batchId}.txt.
6. The browser uploads chunks sequentially, then calls the Worker commit endpoint for each chunk. Sequential uploads limit R2 request bursts and make partial progress visible. The same browser submission key is retained after a failure so already receipted chunks can be skipped on retry.
7. The Worker writes only incoming/{batchId}.meta.json as the final commit marker. It never reads the uploaded .txt object. The health pipeline verifies the actual payload length, hash, line count and indexed-entry count before processing.

The health pipeline independently verifies the payload hash, line count and playlist-body guard before probing or applying state. Client-side preview validation is a convenience, not a trust boundary.

## Worker and storage contract

- GET /api/intake/capabilities: returns the authenticated, current per-chunk and per-submission safety envelope without reading or writing R2.
- POST /api/batches/prepare: validates metadata-only request fields and signs one exact incoming .txt PUT URL. Chunked requests remain within the configured chunk, count and index limits. No raw file bytes or source URLs are accepted.
- POST /api/batches/commit: writes only the incoming .meta.json marker after the browser reports a successful direct R2 upload.
- GET /api/health/latest: reads the fixed reports/current.json pointer and the report object it names, returning an allowlist of aggregate counters.
- GET /api/health/batches/{batchId}: accepts only generated h0- batch IDs and reads the corresponding counts-only reports/batches/{batchId}.json object. It returns 1-based indexes, status, safe reason codes, and optional integer entry counts. It does not read or list incoming objects.
- There is no catalogue, private-manifest, ledger, incoming-read, source-management, live-state, delete, move, list or arbitrary object-key endpoint.
- The Worker does not read the public catalogue index. The browser fetches that published index directly.
- Existing sources cannot be edited, disabled or deleted in v1. Those controls belong to Phase 2.

## Indexed health results

Every source candidate is assigned a stable 1-based index during health-pipeline parsing. Invalid meaningful lines reserve an index. Duplicate candidates retain their own index and receive status duplicate. The per-batch results use these statuses:

- healthy
- failed
- duplicate
- invalid
- deferred

Reason codes are fixed safe values such as no_valid_url, duplicate_in_batch, already_tracked, xtream_auth_failed, fetch_failed, invalid_content, empty_playlist, no_live_entries, scan_limited, sample_failed, probe_error and time_budget. No exception text, URL, hostname, username, password, token or raw manifest value is returned.

For a healthy playlist, the per-batch report includes totalEntries, channels (live) and vod. channels and vod are null unless the prober can classify every entry; totalEntries is null if the bounded scan did not complete.

Applied health runs write small per-batch reports under reports/batches/{batchId}.json. The Worker reads only those reports for the per-batch results view. Dry runs still write nothing to R2; their full indexed results appear in the GitHub Actions run summary. To make results available inside Import History, run an applied health check after reviewing the dry-run summary.

## R2 configuration required for direct uploads

The Worker uses its R2 binding for the commit marker and counts-only reports. It also needs a bucket-scoped R2 API key with **Object Write** permission for the presigned upload URL. It does not need Object Read or List permission on that signing key.

### GitHub Actions secrets for deployment

Add these six **repository Actions secrets** in GitHub under **Settings → Secrets and variables → Actions**. The manual deployment workflow reads these values, validates that none are blank, deploys the Worker, and maps the existing Teclosync S3 credentials to the Worker's runtime names `R2_ACCESS_KEY_ID` and `R2_SECRET_ACCESS_KEY`.

| GitHub Actions secret | Value |
| --- | --- |
| `CLOUDFLARE_API_TOKEN` | Cloudflare API token used by Wrangler to deploy the Worker and manage its secrets. |
| `CLOUDFLARE_ACCOUNT_ID` | Cloudflare account ID that owns the Worker. |
| `INTAKE_TOKEN` | Random bearer token that users enter in the GUI to authenticate intake API requests. |
| `R2_ACCOUNT_ID` | The same Cloudflare account ID, supplied to the Worker as a runtime secret for its R2 S3 endpoint. |
| `TECLOSYNC_S3_ACCESS_KEY_ID` | Existing bucket-scoped Teclosync R2 S3 access key ID. |
| `TECLOSYNC_S3_SECRET_ACCESS_KEY` | Existing matching Teclosync R2 S3 secret access key. |

`CLOUDFLARE_ACCOUNT_ID` and `R2_ACCOUNT_ID` should contain the same account ID. They are separate GitHub secret names because one is used by Wrangler and the other is injected into the Worker's runtime environment.

For the first deployment, create an account-owned Cloudflare API token with the **Workers Admin** permission at the account scope, because the Worker does not exist yet. After the Worker has been created, you can rotate that token to the narrower **Editor** permission scoped to the individual `teclosync-health-intake` Worker. The same Worker permission covers deploying code and managing the Worker's secrets; deploying the R2 binding does not require separate R2 object permissions.

The R2 S3 key is separate from the Cloudflare API token. Reuse the existing `TECLOSYNC_S3_ACCESS_KEY_ID` and `TECLOSYNC_S3_SECRET_ACCESS_KEY` credentials already configured for Teclosync work, provided they remain scoped to `telclosync-state-store` with the permissions required for the presigned upload path. The workflow maps them to the Worker's expected runtime names; no duplicate `R2_ACCESS_KEY_ID` or `R2_SECRET_ACCESS_KEY` GitHub secrets are needed. Never commit or paste any of these values into source files or chat.

### Configure bucket CORS

Browser uploads use a presigned cross-origin PUT, so the R2 bucket must permit the exact GUI origin. In the Cloudflare dashboard, open R2 > telclosync-state-store > Settings > CORS Policy and add a rule similar to:

    [
      {
        "AllowedOrigins": [
          "https://<your-workers-subdomain>.workers.dev"
        ],
        "AllowedMethods": ["PUT"],
        "AllowedHeaders": ["content-type", "x-amz-meta-sha256"],
        "ExposeHeaders": ["ETag"],
        "MaxAgeSeconds": 3600
      }
    ]

Replace the origin with the actual Worker URL after deployment. Add localhost:8787 only when you intentionally use local development. Do not use wildcard origins. CORS should allow only PUT; the GUI does not need browser GET, HEAD or DELETE access to the private bucket.

## Deploy and access the GUI

Deployment is **manual only**. After this PR is merged and the six GitHub Actions secrets plus the R2 CORS rule are configured:

1. Open the repository's **Actions** tab.
2. Select **Deploy Teclosync intake Worker**.
3. Click **Run workflow**, make sure the branch is `main`, and start the run.

The workflow has only the `workflow_dispatch` trigger. It rejects any dispatch whose ref is not `refs/heads/main`, checks that all six secrets are present before contacting Cloudflare, bootstraps the Worker on its first run, synchronizes the four runtime secrets as one bulk update, and then deploys the current Worker code. The resulting workers.dev URL is added to the Actions run summary (and appears in Wrangler output). It does not submit playlist batches or modify catalogue, health, or production R2 data.

Open the reported Worker URL in your browser, select **Add Playlists**, enter the `INTAKE_TOKEN` value and press **Connect**. The Overview loads the public published catalogue and Copy buttons. Use Add Playlists to paste a source list or upload a .txt file; the preview shows each candidate as #1, #2, etc. without displaying the source URL.

For a first test, submit a small batch and run the Teclosync health workflow in its default dry-run mode. Inspect the indexed batchResults in that GitHub Actions run's Summary; the dry run does not write state or reports to R2. After reviewing those results, an explicitly applied health run publishes per-batch reports, and **Import History > View results** displays the indexed statuses and entry counts in the GUI.

## Local checks

Requirements: Node.js 20+.

    cd intake/worker
    npm test

The repository validation workflow also runs Python compilation/configuration checks, the complete Python suite, browser-module syntax checks and the Worker test suite.

## Health report semantics

The PWA displays the latest applied health summary. Dry-run results are not persisted to R2. Use the health workflow link to run or inspect checks. After an applied run, refresh the report or open the corresponding batch in Import History.

## Phase boundary

V1 intentionally does not edit, disable, delete or otherwise manage existing sources. Those controls belong in a separate Phase 2 design and PR, with a different authorization and state-mutation review.
