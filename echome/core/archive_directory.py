"""Offline, readable preservation layout derived from a verified archive stream."""

import base64
import hashlib
import json
import re
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from echome.core.archive import ArchiveError
from echome.core.archive_transfer import (
    FORMAT,
    MAX_LINE,
    canonical,
    digest,
    private_output,
    read_line,
    verify_export,
    verify_row,
)


def write_object(directory: Path, data: bytes, suffix: str) -> str:
    name = digest(data)
    path = directory / (name + suffix)
    if not path.exists():
        path.write_bytes(data)
        path.chmod(0o600)
    return name


def read_object(directory: Path, name: str, suffix: str) -> bytes:
    if not re.fullmatch(r"[0-9a-f]{64}", name):
        raise ArchiveError("invalid_object_reference")
    path = directory / (name + suffix)
    if path.is_symlink() or path.stat().st_size > MAX_LINE:
        raise ArchiveError("invalid_object")
    data = path.read_bytes()
    if digest(data) != name:
        raise ArchiveError("invalid_object_checksum")
    return data


def pretty(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    path.chmod(0o600)


def write_views(
    directory: Path,
    latest: dict[str, dict[str, Any]],
    history: dict[str, dict[int, str]],
    references: dict[str, list[dict[str, Any]]],
) -> None:
    """Give unassigned records and cited past revisions stable, offline entry points."""
    for axis in ("month", "kind", "people", "devices", "topics", "projects", "state_key"):
        view: dict[str, list[str]] = {}
        for key, meta in latest.items():
            labels = [meta[axis]] if axis in meta else meta["labels"][axis]
            for label in dict.fromkeys(labels):
                if label:
                    view.setdefault(label, []).append(key)
        pretty(directory / (axis + ".json"), view)
    unassigned = [key for key, meta in latest.items() if not meta["labels"]["projects"]]
    pretty(directory / "unassigned.json", unassigned)
    pretty(directory / "history.json", history)
    pretty(directory / "references.json", references)


def unpack(source: Path, target: Path, expected: str) -> dict[str, Any]:
    """Names are generated from sequence numbers and digests, never untrusted filenames."""
    if target.exists() or target.is_symlink():
        raise ArchiveError("choose_new_directory")
    latest: dict[str, dict[str, Any]] = {}
    history: dict[str, dict[int, str]] = {}
    references: dict[str, list[dict[str, Any]]] = {}
    with source.open("rb") as stream, tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        seals = verify_export(stream, expected)
        root = Path(tmp) / "tree"
        root.mkdir(mode=0o700)
        for folder in ("versions", "texts", "attachments", "views"):
            (root / folder).mkdir(mode=0o700)
        stream.seek(0)
        read_line(stream)
        for position, seal in enumerate(seals, 1):
            row = verify_row(read_line(stream), position)
            if row["seal"] != seal:
                raise ArchiveError("snapshot_changed_during_read")
            version = row["snapshot"]
            for blob in version.pop("blobs"):
                raw = base64.b64decode(blob["content_b64"], validate=True)
                write_object(root / "attachments", raw, ".bin")
            record = version["record"]
            for entry in record["entries"]:
                raw = entry.pop("text").encode("utf-8")
                entry["text_sha256"] = write_object(root / "texts", raw, ".txt")
            file = f"versions/{position:012d}.json"
            pretty(root / file, row)
            month = datetime.fromisoformat(record["occurred_at"]).astimezone(UTC).strftime("%Y-%m")
            key = record["key"]
            history.setdefault(key, {})[version["revision"]] = file
            if record.get("evidence"):
                references[key] = [
                    {**ref, "version_file": history[ref["key"]][ref["revision"]]}
                    for ref in record["evidence"]
                ]
            latest[key] = {
                "version_file": file,
                "title": record["title"],
                "revision": version["revision"],
                "occurred_at": record["occurred_at"],
                "state_key": record.get("state_key"),
                "month": month,
                "kind": record["kind"],
                "labels": record["labels"],
            }
        write_views(root / "views", latest, history, references)
        pretty(
            root / "catalog.json",
            {
                "format": FORMAT,
                "sha256": expected,
                "versions": len(seals),
                "latest": latest,
                "text_path": "texts/{text_sha256}.txt",
                "attachment_path": "attachments/{digest}.bin",
                "view_time_zone": "UTC",
            },
        )
        root.rename(target)
    return {"versions": len(seals), "records": len(latest), "sha256": expected}


def repack(source: Path, target: Path, expected: str) -> dict[str, Any]:
    """Regenerate the canonical transfer stream. Ignore all disposable directory views."""
    for name in ("versions", "texts", "attachments", "catalog.json"):
        if (source / name).is_symlink():
            raise ArchiveError("invalid_directory")
    data = json.loads((source / "catalog.json").read_bytes())
    total = data["versions"]
    if (
        data["format"] != FORMAT
        or data["sha256"] != expected
        or not isinstance(total, int)
        or total < 0
    ):
        raise ArchiveError("archive_checksum_mismatch")
    with private_output(target) as out:
        fingerprint = hashlib.sha256()
        header = canonical({"format": FORMAT, "versions": total}) + b"\n"
        out.write(header)
        fingerprint.update(header)
        for index in range(1, total + 1):
            path = source / "versions" / f"{index:012d}.json"
            if path.is_symlink() or path.stat().st_size > MAX_LINE:
                raise ArchiveError("invalid_version_file")
            row = json.loads(path.read_bytes())
            version = row["snapshot"]
            record = version["record"]
            for entry in record["entries"]:
                raw = read_object(source / "texts", entry.pop("text_sha256"), ".txt")
                entry["text"] = raw.decode("utf-8")
            version["blobs"] = []
            for name in sorted({item["digest"] for item in record["attachments"]}):
                raw = read_object(source / "attachments", name, ".bin")
                version["blobs"].append(
                    {"digest": name, "content_b64": base64.b64encode(raw).decode()}
                )
            line = canonical(row) + b"\n"
            verify_row(line, index)
            fingerprint.update(line)
            out.write(line)
        if fingerprint.hexdigest() != expected:
            raise ArchiveError("archive_checksum_mismatch")
        out.write(canonical({"end": total, "sha256": expected}) + b"\n")
    return {"versions": total, "sha256": expected}
