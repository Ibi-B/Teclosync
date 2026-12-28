#!/usr/bin/env python3
"""Read-only inventory of private Teclosync playlist release catalogues.

Only reads current.json and catalogue.json objects. It never downloads playlist
bodies, so credential-bearing stream URLs are never read into the audit.
"""
import json
import os
import re
import sys
from pathlib import PurePosixPath
from pathlib import Path

import boto3
from botocore.config import Config


REPORT = Path("state/diagnostics/private-playlist-r2-audit.json")
PREFIX_RE = re.compile(r"[a-z0-9][a-z0-9_-]*(/[a-z0-9][a-z0-9_-]*)*")


def required_env(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError("missing_required_environment:" + name)
    return value


def make_client():
    return boto3.client(
        "s3",
        endpoint_url=required_env("TECLOSYNC_S3_ENDPOINT"),
        region_name=os.environ.get("TECLOSYNC_S3_REGION", "auto"),
        aws_access_key_id=required_env("TECLOSYNC_S3_ACCESS_KEY_ID"),
        aws_secret_access_key=required_env("TECLOSYNC_S3_SECRET_ACCESS_KEY"),
        config=Config(
            retries={"mode": "adaptive", "max_attempts": 6},
            s3={"addressing_style": "path"},
        ),
    )


def read_bytes(s3, bucket, key):
    body = s3.get_object(Bucket=bucket, Key=key)["Body"]
    try:
        return body.read()
    finally:
        body.close()


def read_json(s3, bucket, key):
    return json.loads(read_bytes(s3, bucket, key))


def list_release_ids(s3, bucket, prefix):
    paginator = s3.get_paginator("list_objects_v2")
    ids = []
    for page in paginator.paginate(
        Bucket=bucket, Prefix=f"{prefix}/releases/", Delimiter="/"
    ):
        for item in page.get("CommonPrefixes", []):
            release_id = item["Prefix"].rstrip("/").rsplit("/", 1)[-1]
            if not release_id or "/" in release_id:
                raise RuntimeError("invalid_private_release_prefix")
            ids.append(release_id)
    return sorted(set(ids))


def read_catalogue(s3, bucket, prefix, release_id):
    key = f"{prefix}/releases/{release_id}/catalogue.json"
    catalogue = read_json(s3, bucket, key)
    if not isinstance(catalogue, dict):
        raise RuntimeError("private_catalogue_invalid:" + release_id)
    if catalogue.get("releaseId") != release_id:
        raise RuntimeError("private_catalogue_release_id_mismatch:" + release_id)
    playlists = catalogue.get("playlists")
    if not isinstance(playlists, list):
        raise RuntimeError("private_catalogue_playlists_missing:" + release_id)

    by_id = {}
    for playlist in playlists:
        if not isinstance(playlist, dict):
            raise RuntimeError("private_catalogue_playlist_invalid:" + release_id)
        source_id = playlist.get("id")
        count = playlist.get("channelCount")
        path = playlist.get("path")
        if not isinstance(source_id, str) or not source_id.strip():
            raise RuntimeError("private_catalogue_source_id_missing:" + release_id)
        if source_id in by_id:
            raise RuntimeError("private_catalogue_duplicate_source_id:" + release_id)
        if not isinstance(count, int) or count < 1:
            raise RuntimeError("private_catalogue_channel_count_invalid:" + release_id)
        if not isinstance(path, str):
            raise RuntimeError("private_catalogue_playlist_path_missing:" + release_id)
        posix = PurePosixPath(path)
        expected = f"releases/{release_id}/playlists/{source_id}.m3u8"
        if posix.is_absolute() or ".." in posix.parts or path != expected:
            raise RuntimeError("private_catalogue_playlist_path_invalid:" + release_id)
        by_id[source_id] = count

    if catalogue.get("playlistCount") != len(by_id):
        raise RuntimeError("private_catalogue_playlist_total_mismatch:" + release_id)
    if catalogue.get("channelCount") != sum(by_id.values()):
        raise RuntimeError("private_catalogue_channel_total_mismatch:" + release_id)
    return {
        "release_id": release_id,
        "generated_at": catalogue.get("generatedAt"),
        "playlist_count": len(by_id),
        "channel_count": sum(by_id.values()),
        "source_channel_counts": by_id,
    }


def run():
    bucket = required_env("TECLOSYNC_S3_BUCKET")
    prefix = (os.environ.get("TECLOSYNC_PRIVATE_PREFIX") or "private").strip("/")
    state_prefix = os.environ.get("TECLOSYNC_S3_PREFIX", "").strip("/")
    if not PREFIX_RE.fullmatch(prefix):
        raise RuntimeError("private_prefix_invalid")
    if state_prefix and (
        prefix == state_prefix
        or prefix.startswith(state_prefix + "/")
        or state_prefix.startswith(prefix + "/")
    ):
        raise RuntimeError("private_prefix_overlaps_canonical_state_prefix")

    s3 = make_client()
    pointer_key = f"{prefix}/current.json"
    pointer = read_json(s3, bucket, pointer_key)
    if not isinstance(pointer, dict):
        raise RuntimeError("private_current_pointer_invalid")
    current_id = pointer.get("run_id")
    expected_catalogue_key = f"{prefix}/releases/{current_id}/catalogue.json"
    if not current_id or pointer.get("catalogue_key") != expected_catalogue_key:
        raise RuntimeError("private_current_pointer_path_mismatch")

    release_ids = list_release_ids(s3, bucket, prefix)
    if current_id not in release_ids:
        raise RuntimeError("private_current_release_not_listed")

    catalogue_key = pointer["catalogue_key"]
    catalogue_bytes = read_bytes(s3, bucket, catalogue_key)
    import hashlib
    actual_catalogue_sha = hashlib.sha256(catalogue_bytes).hexdigest()
    expected_catalogue_sha = pointer.get("catalogue_sha256")
    if expected_catalogue_sha and actual_catalogue_sha != expected_catalogue_sha:
        raise RuntimeError("private_current_catalogue_hash_mismatch")

    releases = [
        read_catalogue(s3, bucket, prefix, release_id)
        for release_id in release_ids
    ]
    by_release = {item["release_id"]: item for item in releases}
    current = by_release[current_id]
    if current["playlist_count"] != pointer.get("playlist_count"):
        raise RuntimeError("private_pointer_playlist_count_mismatch")
    if current["channel_count"] != pointer.get("channel_count"):
        raise RuntimeError("private_pointer_channel_count_mismatch")

    all_ids = set().union(*(set(item["source_channel_counts"]) for item in releases))
    current_ids = set(current["source_channel_counts"])
    comparisons = []
    for older, newer in zip(releases, releases[1:]):
        old_counts = older["source_channel_counts"]
        new_counts = newer["source_channel_counts"]
        old_ids, new_ids = set(old_counts), set(new_counts)
        comparisons.append({
            "from_release": older["release_id"],
            "to_release": newer["release_id"],
            "added_source_ids": sorted(new_ids - old_ids),
            "removed_source_ids": sorted(old_ids - new_ids),
            "channel_count_changes": {
                source_id: {"before": old_counts[source_id], "after": new_counts[source_id]}
                for source_id in sorted(old_ids & new_ids)
                if old_counts[source_id] != new_counts[source_id]
            },
        })

    historical_only = sorted(all_ids - current_ids)
    return {
        "success": True,
        "read_only": True,
        "private_prefix": prefix,
        "current_pointer": {
            "run_id": current_id,
            "catalogue_key": pointer["catalogue_key"],
            "catalogue_sha256_verified": bool(expected_catalogue_sha and actual_catalogue_sha == expected_catalogue_sha),
        },
        "release_count": len(releases),
        "latest_release_id_by_timestamp_sort": release_ids[-1] if release_ids else None,
        "current_pointer_is_latest_release": bool(release_ids and current_id == release_ids[-1]),
        "releases": [
            {
                "release_id": item["release_id"],
                "generated_at": item["generated_at"],
                "playlist_count": item["playlist_count"],
                "channel_count": item["channel_count"],
            }
            for item in releases
        ],
        "current_playlist_count": current["playlist_count"],
        "current_channel_count": current["channel_count"],
        "historical_only_source_ids": historical_only,
        "historical_only_source_count": len(historical_only),
        "adjacent_release_comparisons": comparisons,
        "catalogue_source_count_union": len(all_ids),
        "note": "Playlist bodies were not downloaded; stream URLs and credentials were not inspected.",
    }


def main():
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    try:
        result = run()
    except Exception as error:
        result = {
            "success": False,
            "read_only": True,
            "error": f"{type(error).__name__}: {error}",
        }
    REPORT.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if result.get("success") else 1


if __name__ == "__main__":
    sys.exit(main())
