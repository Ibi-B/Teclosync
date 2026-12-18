from __future__ import annotations
import re, sys

_URL = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://\S+")
_CRED = re.compile(r"(?i)\b(username|password|user|pass|token)=[^&\s]+")


def redact(text: str) -> str:
    return _CRED.sub(lambda m: f"{m.group(1)}=***", _URL.sub("[url]", str(text)))


def guarded(fn, argv=None) -> int:
    sys.tracebacklimit = 0
    try:
        return fn(argv)
    except SystemExit:
        raise
    except BaseException as error:
        print(f"error:{type(error).__name__}:{redact(error)[:200]}", file=sys.stderr)
        return 1
