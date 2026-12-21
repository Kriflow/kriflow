"""The one hashing helper (Disposable Runs, ADR 0038): sha256 over canonical JSON for Result
Keys and gate Content Hashes, and over file bytes for blobs and the Template fingerprint, so all
of them always agree. Shared here because Runs keys stages and Connectors fingerprints
Templates."""

import hashlib
import json
from pathlib import Path
from typing import Any


def canonical(value: Any) -> bytes:
    """`value` as canonical JSON: sorted keys, no whitespace, UTF-8."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def content_hash(value: Any) -> str:
    """The sha256 of `value`'s canonical JSON, as hex."""
    return hashlib.sha256(canonical(value)).hexdigest()


def file_digest(path: Path) -> bytes:
    """The sha256 of a file's bytes, streamed (a render may be gigabytes)."""
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").digest()
