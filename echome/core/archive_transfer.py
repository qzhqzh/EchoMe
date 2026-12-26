"""Versioned JSONL snapshots with checksums, original bytes and no reusable grants."""

import base64
import hashlib
import json
import os
import secrets
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Any, BinaryIO

from echome.core.archive import ArchiveError, ArchiveProfile

FORMAT = "echome.archive.export.v1"
MAX_LINE = 16 * 1024 * 1024


def canonical(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@contextmanager
def private_output(path: Path) -> Iterator[IO[bytes]]:
    """Do not overwrite a user file or present an interrupted write as a valid export."""
    fd, name = tempfile.mkstemp(dir=path.parent)
    with os.fdopen(fd, "wb") as stream:
        try:
            yield stream
            stream.flush()
            os.fsync(stream.fileno())
            os.link(name, path)
        finally:
            Path(name).unlink(missing_ok=True)


def verify_row(raw: bytes, position: int) -> dict[str, Any]:
    row = json.loads(raw)
    if not isinstance(row, dict) or set(row) != {"snapshot", "seal"}:
        raise ArchiveError("invalid_snapshot_envelope")
    version = row["snapshot"]
    if version["position"] != position or digest(canonical(version)) != row["seal"]:
        raise ArchiveError("snapshot_integrity_error")
    record = version["record"]
    if digest(canonical(record)) != version["digest"]:
        raise ArchiveError("record_integrity_error")
    blobs = set()
    for blob in version["blobs"]:
        if digest(base64.b64decode(blob["content_b64"], validate=True)) != blob["digest"]:
            raise ArchiveError("attachment_integrity_error")
        blobs.add(blob["digest"])
    if blobs != {file["digest"] for file in record["attachments"]}:
        raise ArchiveError("attachment_missing")
    return row


async def export_archive(profile: ArchiveProfile, dest: Path) -> dict[str, Any]:
    fingerprint = hashlib.sha256()
    first = await profile.post("export", {})
    through = first["through"]
    with private_output(dest) as out:
        header = canonical({"format": FORMAT, "versions": through}) + b"\n"
        out.write(header)
        fingerprint.update(header)
        for position in range(1, through + 1):
            response = (
                first
                if position == 1
                else await profile.post("export", {"after": position - 1, "through": through})
            )
            raw = canonical({"snapshot": response["snapshot"], "seal": response["seal"]}) + b"\n"
            if len(raw) > MAX_LINE:
                raise ArchiveError("oversized_snapshot")
            verify_row(raw, position)
            fingerprint.update(raw)
            out.write(raw)
        out.write(canonical({"end": through, "sha256": fingerprint.hexdigest()}) + b"\n")
    return {"format": FORMAT, "versions": through, "sha256": fingerprint.hexdigest()}


def read_line(stream: BinaryIO) -> bytes:
    line = stream.readline(MAX_LINE + 1)
    if len(line) > MAX_LINE or not line.endswith(b"\n"):
        raise ArchiveError("invalid_snapshot_line")
    return line


def verify_export(stream: BinaryIO, expected: str) -> list[str]:
    """Verify all rows before the first request. Pin each seal for the second pass."""
    stream.seek(0)
    raw = read_line(stream)
    header = json.loads(raw)
    if header.get("format") != FORMAT or not isinstance(header.get("versions"), int):
        raise ArchiveError("unsupported_archive_format")
    through = header["versions"]
    if through < 0:
        raise ArchiveError("invalid_version_count")
    fingerprint = hashlib.sha256(raw)
    seals = []
    for position in range(1, through + 1):
        raw = read_line(stream)
        seals.append(verify_row(raw, position)["seal"])
        fingerprint.update(raw)
    footer = json.loads(read_line(stream))
    if (
        not secrets.compare_digest(fingerprint.hexdigest(), expected)
        or footer != {"end": through, "sha256": expected}
        or stream.read(1)
    ):
        raise ArchiveError("archive_checksum_mismatch")
    return seals


async def restore_archive(profile: ArchiveProfile, path: Path, expected: str) -> dict[str, int]:
    """Require an empty or exact prefix target. Safe to resume by repeating the command."""
    restored = 0
    with path.open("rb") as stream:
        seals = verify_export(stream, expected)
        target = await profile.post("read", {"action": "status"})
        if target["versions"] > len(seals):
            raise ArchiveError("restore_target_not_empty_or_prefix")
        stream.seek(0)
        read_line(stream)
        for position, seal in enumerate(seals, 1):
            row = verify_row(read_line(stream), position)
            if row["seal"] != seal:
                raise ArchiveError("snapshot_changed_during_restore")
            result = await profile.post("restore", row, timeout=120)
            restored += result["action"] == "restored"
    return {"versions": len(seals), "restored": restored, "unchanged": len(seals) - restored}


async def reindex_archive(profile: ArchiveProfile) -> dict[str, int]:
    payload: dict[str, Any] = {}
    totals = {"versions": 0, "passages": 0, "vectors": 0}
    while True:
        page = await profile.post("reindex", payload, timeout=120)
        totals["versions"] = page["through"]
        for key in ("passages", "vectors"):
            totals[key] += page.get(key, 0)
        if page["next"] is None:
            return totals
        payload = {"after": page["next"], "through": page["through"]}
