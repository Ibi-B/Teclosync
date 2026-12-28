"""Fail closed when unsafe URLs appear in the public IPTV export tree."""
import json
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

from teclosync.public_export import (
    _ARTWORK_SCHEMES,
    _PUBLIC_STREAM_SCHEMES,
    _is_redistributable_url,
)

_URL = re.compile(r"""[A-Za-z][A-Za-z0-9+.-]*://[^\s"'<>]+""")


def _urls(value):
    if isinstance(value, str):
        for match in _URL.findall(value):
            yield match.rstrip(".,;")
    elif isinstance(value, dict):
        for child in value.values():
            yield from _urls(child)
    elif isinstance(value, list):
        for child in value:
            yield from _urls(child)


def find_unsafe_public_urls(root):
    """Return file/line diagnostics without ever echoing potentially secret URLs."""
    root = Path(root)
    if not root.is_dir():
        return [f"{root}: public IPTV directory does not exist"]

    failures = []
    files = sorted(path for path in root.rglob("*") if path.is_file())
    for path in files:
        relative = path.relative_to(root)
        if path.suffix.lower() in {".m3u", ".m3u8"}:
            try:
                with path.open("r", encoding="utf-8-sig", errors="replace") as stream:
                    for line_number, line in enumerate(stream, 1):
                        for value in _urls(line):
                            try:
                                scheme = urlsplit(value).scheme.lower()
                            except ValueError:
                                scheme = ""
                            allowed = _ARTWORK_SCHEMES if scheme in _ARTWORK_SCHEMES else _PUBLIC_STREAM_SCHEMES
                            if not _is_redistributable_url(value, allowed):
                                failures.append(f"{relative}:{line_number}: unsafe URL")
            except OSError:
                failures.append(f"{relative}: could not read public playlist")
        elif path.name == "catalogue.json":
            try:
                document = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError):
                failures.append(f"{relative}: invalid public catalogue JSON")
                continue
            for value in _urls(document):
                try:
                    scheme = urlsplit(value).scheme.lower()
                except ValueError:
                    scheme = ""
                allowed = _ARTWORK_SCHEMES if scheme in _ARTWORK_SCHEMES else _PUBLIC_STREAM_SCHEMES
                if not _is_redistributable_url(value, allowed):
                    failures.append(f"{relative}: unsafe URL")
    return failures


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) != 1:
        print("usage: python -m teclosync.public_export_guard PUBLIC_IPTV_DIR", file=sys.stderr)
        return 2
    failures = find_unsafe_public_urls(argv[0])
    if failures:
        for failure in failures:
            print(f"::error::{failure}")
        return 1
    print("Public IPTV credential guard passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
