from __future__ import annotations
import os
from pathlib import Path


class LocalStore:
    """Directory-backed store with the same interface as HealthStore (tests, offline dry runs)."""

    def __init__(self, root):
        self.root = Path(root)

    def _p(self, rel: str) -> Path:
        return self.root / rel

    def get(self, rel: str):
        p = self._p(rel)
        return p.read_bytes() if p.is_file() else None

    def put(self, rel: str, payload: bytes) -> None:
        p = self._p(rel)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(payload)

    def delete(self, rel: str) -> None:
        self._p(rel).unlink(missing_ok=True)

    def list_keys(self, rel_prefix: str) -> list[str]:
        base = self._p(rel_prefix)
        if not base.is_dir():
            return []
        return sorted(str(p.relative_to(self.root)).replace(os.sep, "/") for p in base.rglob("*") if p.is_file())

    def move(self, src: str, dst: str) -> bool:
        payload = self.get(src)
        if payload is None:
            return False
        self.put(dst, payload)
        self.delete(src)
        return True
