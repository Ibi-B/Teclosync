# SVT resolver descriptors — Slice 1

Status: descriptor implementation / unpublished fixture only.

## Safety and publication boundary

SVT resolver generation is opt-in via
`scripts/generate_svt_resolver_fixture.py --enable-svt-resolver-generation`.
The script writes a local fixture only. It is not wired into the default refresh,
artifact builder, public export, R2 publication, or immutable release playlists.
Default builds continue to ingest and retain the existing static SVT records
without replacing, filtering, or deduplicating them.

## URI allowlist

The accepted resolver URI is constrained to exactly:

`^beasted-resolve://svt-play/ch-(svt1|svt2|svt24|barnkanalen|kunskapskanalen)$`

The implementation uses a full-match regex. It does not accept wildcard schemes,
suffixes, query strings, userinfo, or arbitrary provider/channel identifiers.

## EPG identity convention

The M3U tvg-id values use the existing IPTV-Org Swedish catalogue convention:
- SVT1: `SVT1.se@HD`
- SVT2: `SVT2.se@HD`
- SVT24 and Barnkanalen: `SVTBarnSVT24.se@HD` (shared combined EPG identity)
- Kunskapskanalen: `Kunskapskanalen.se@HD`

This preserves distinct resolver/channel IDs for SVT24 and Barnkanalen while
retaining the provider's shared combined EPG identity. No catalogue deduplication
is performed in Teclosync Slice 1. Existing static rows remain untouched.

## Slice 2 handoff

BeastED must:
1. Parse and preserve the custom scheme as a URI, not rewrite it to HTTP(S).
2. Preserve `x-provider`, `x-resolver`, and `x-channel-id` attributes.
3. Treat the URI as logical resolver identity and route it to an SVT resolver
   only when the exact allowlist matches.
4. Resolve at runtime against the SVT API, selecting validated HTTPS HLS/DASH
   references; never persist transient CDN URLs in catalogue state.
5. Keep live-playback and timeshift/DVR capabilities separate and conservative.
6. Maintain safe error handling and redact signed URLs/tokens from diagnostics.

The generated M3U is a BeastED-specific fixture and is intentionally not a
public Teclosync release artifact in this slice.
