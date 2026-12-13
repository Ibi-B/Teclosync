from __future__ import annotations
import os

from teclosync.external_state import ExternalStateError, SnapshotStore


class HealthStore(SnapshotStore):
    """R2 access for the health subtree. All keys are relative to the store prefix."""

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        names = ("TECLOSYNC_S3_BUCKET", "TECLOSYNC_S3_ENDPOINT",
                 "TECLOSYNC_S3_ACCESS_KEY_ID", "TECLOSYNC_S3_SECRET_ACCESS_KEY")
        missing = [n for n in names if not env.get(n)]
        if missing:
            raise ExternalStateError("health_store_env_missing:" + ",".join(missing))
        return cls(env["TECLOSYNC_S3_BUCKET"], env["TECLOSYNC_S3_ENDPOINT"],
                   env["TECLOSYNC_S3_ACCESS_KEY_ID"], env["TECLOSYNC_S3_SECRET_ACCESS_KEY"],
                   prefix=env.get("TECLOSYNC_S3_PREFIX") or "telclosync/state",
                   region=env.get("TECLOSYNC_S3_REGION") or "auto")

    def get(self, rel: str):
        try:
            return self.download_to_bytes(self.object_key(rel))
        except self.client.exceptions.ClientError as error:
            if self._missing_key(error):
                return None
            raise

    def put(self, rel: str, payload: bytes) -> None:
        self._put_verified_bytes(self.object_key(rel), payload)

    def delete(self, rel: str) -> None:
        self.client.delete_object(Bucket=self.bucket, Key=self.object_key(rel))

    def list_keys(self, rel_prefix: str) -> list[str]:
        prefix = self.object_key(rel_prefix).rstrip("/") + "/"
        root = f"{self.prefix}/" if self.prefix else ""
        keys = []
        for page in self.client.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=prefix):
            keys += [item["Key"][len(root):] for item in page.get("Contents", [])]
        return sorted(keys)

    def move(self, src: str, dst: str) -> bool:
        payload = self.get(src)
        if payload is None:
            return False
        self.put(dst, payload)
        self.delete(src)
        return True
