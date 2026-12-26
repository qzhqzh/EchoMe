"""Atomic, idempotent ingestion and prefix-verifiable, portable recovery."""

import base64
import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import undefer

from app.models.archive import ArchiveBlob
from app.models.archive import ArchiveVersion as Version
from app.schemas.archive import (
    SOURCES,
    Batch,
    Blob,
    Cursor,
    FileRequest,
    Record,
    Restore,
    Snapshot,
    checksum,
)
from app.services.archive_index import index_record, last_position, next_version, sensitive
from app.services.content_safety import find_sensitive_artifact


def native_hash(record: Record) -> str | None:
    if not record.origin:
        return None
    return checksum([record.origin.system, record.origin.native_id])


@dataclass
class Change:
    record: Record
    previous: Version | None
    revision: int
    digest: str
    action: str

    def describe(self) -> dict[str, Any]:
        return {
            "key": self.record.key,
            "kind": self.record.kind,
            "revision": self.revision,
            "digest": self.digest,
            "action": self.action,
            "entries": len(self.record.entries),
            "attachments": len(self.record.attachments),
            "evidence": len(self.record.evidence),
            "replaces": self.previous.digest if self.previous else None,
        }


async def version_for(
    db: AsyncSession,
    owner: str,
    key: str,
    revision: int | None = None,
) -> Version | None:
    result: Version | None = await db.scalar(
        select(Version)
        .options(undefer(Version.payload))
        .where(
            Version.owner == owner,
            Version.key == key,
            Version.revision == revision if revision is not None else Version.latest,
        )
    )
    return result


async def plan_changes(db: AsyncSession, owner: str, records: list[Record]) -> list[Change]:
    # Topological order is also the restore order. A claim may cite originals only.
    records = sorted(records, key=lambda item: item.kind not in SOURCES)
    by_id = {native_hash(item): item.key for item in records if item.origin}
    if len(by_id) != sum(item.origin is not None for item in records):
        raise HTTPException(409, "duplicate_native_source")
    assigned = (
        await db.execute(
            select(Version.native_hash, Version.key).where(
                Version.owner == owner, Version.latest, Version.native_hash.in_(list(by_id))
            )
        )
    ).all()
    if any(by_id[identity] != key for identity, key in assigned):
        raise HTTPException(409, "source_already_registered")
    keys = {r.key for r in records} | {ref.key for r in records for ref in r.evidence}
    tips = {
        v.key: v
        for v in (
            await db.scalars(
                select(Version).where(Version.owner == owner, Version.latest, Version.key.in_(keys))
            )
        ).all()
    }
    sources: dict[str, tuple[int, str, dict[str, str]]] = {}
    results = []
    for record in records:
        payload = record.model_dump(mode="json")
        encoded = json.dumps(payload, ensure_ascii=False)
        # Keep even a standalone restore request below the bounded transport size.
        if len(encoded.encode()) > 3_000_000:
            raise HTTPException(413, "archive_record_too_large")
        if sensitive(encoded):
            raise HTTPException(422, "potential_credential_in_archive")
        previous = tips.get(record.key)
        digest = checksum(payload)
        if previous and (
            previous.kind != record.kind
            or previous.native_hash != native_hash(record)
            or previous.state_key != record.state_key
            or (record.kind == "fact" and previous.occurred_at != record.occurred_at)
        ):
            raise HTTPException(409, "record_identity_changed")
        same = previous is not None and previous.digest == digest
        revision = (previous.revision if previous else 0) + int(not same)
        action = "unchanged" if same else ("revise" if previous else "create")
        results.append(Change(record, previous, revision, digest, action))
        if record.origin:
            sources[record.key] = (revision, record.kind, {e.id: e.role for e in record.entries})
        if same:
            continue
        evidence_roles: set[tuple[str, str]] = set()
        for ref in record.evidence:
            if ref.key not in sources:
                source = tips.get(ref.key)
                if not source or source.kind not in SOURCES:
                    raise HTTPException(409, "source_missing")
                await db.refresh(source, ["payload"])
                sources[ref.key] = (
                    source.revision,
                    source.kind,
                    {e["id"]: e["role"] for e in source.payload["entries"]},
                )
            current, kind, entries = sources[ref.key]
            if ref.revision != current or ref.entry not in entries:
                raise HTTPException(409, "evidence_changed_or_missing")
            evidence_roles.add((kind, entries[ref.entry]))
        if record.status == "confirmed" and ("chat", "user") not in evidence_roles:
            raise HTTPException(409, "user_confirmation_needs_user_evidence")
        if record.status == "verified" and not (
            ("journal", "author") in evidence_roles
            or any(role == "tool" for _, role in evidence_roles)
        ):
            raise HTTPException(409, "verification_needs_a_log_or_tool")
    return results


async def check_attachments(
    db: AsyncSession,
    owner: str,
    records: Sequence[Record],
    blobs: list[Blob],
) -> dict[str, bytes]:
    supplied = {blob.digest: blob.decode() for blob in blobs}
    files = [file for r in records for file in r.attachments]
    needed = {file.digest for file in files}
    if set(supplied) - needed:
        raise ValueError("unused blob")
    known: dict[str, int] = {}
    if needed:
        sizes = await db.execute(
            select(ArchiveBlob.digest, func.octet_length(ArchiveBlob.content)).where(
                ArchiveBlob.owner == owner, ArchiveBlob.digest.in_(needed)
            )
        )
        known = {key: size for key, size in sizes}
    if needed - known.keys() - set(supplied):
        raise HTTPException(409, "missing_attachment")
    for record in records:
        references = {a.digest for a in record.attachments}
        if sum(known[d] if d in known else len(supplied[d]) for d in references) > 6_000_000:
            raise HTTPException(413, "attachment_limit")
    for file in files:
        raw = supplied.get(file.digest, b"")
        text = raw.decode("utf-8", errors="ignore")
        if find_sensitive_artifact(file.filename, text) or sensitive(text):
            raise HTTPException(422, "potential_credential_in_attachment")
    return {digest: raw for digest, raw in supplied.items() if digest not in known}


async def append_changes(
    db: AsyncSession,
    owner: str,
    changes: list[Change],
    new_blobs: dict[str, bytes],
    batch: str,
    recorded_at: datetime,
) -> dict[str, int]:
    position = await last_position(db, owner)
    previous_time = await db.scalar(
        select(Version.recorded_at).where(Version.owner == owner, Version.position == position)
    )
    if previous_time and recorded_at < previous_time:
        raise HTTPException(409, "archive_time_order")
    for digest, raw in new_blobs.items():
        db.add(ArchiveBlob(owner=owner, digest=digest, content=raw))
    counts = {"versions": 0, "passages": 0, "vectors": 0, "blobs": len(new_blobs)}
    embed = True
    for change in changes:
        if change.action == "unchanged":
            continue
        record = change.record
        position += 1
        if change.previous:
            change.previous.latest = False
            await db.flush()
        version = Version(
            owner=owner,
            key=record.key,
            revision=change.revision,
            position=position,
            latest=True,
            kind=record.kind,
            title=record.title,
            native_hash=native_hash(record),
            recorded_at=recorded_at,
            occurred_at=record.occurred_at,
            state_key=record.state_key,
            digest=change.digest,
            batch=batch,
            labels=record.labels.model_dump(mode="json"),
            sources=sorted({e.key for e in record.evidence}),
            payload=record.model_dump(mode="json"),
        )
        db.add(version)
        await db.flush()
        index = await index_record(db, version, record, embed=embed)
        embed = embed and index["passages"] == index["vectors"]
        counts["versions"] += 1
        counts["passages"] += index["passages"]
        counts["vectors"] += index["vectors"]
    return counts


async def ingest(
    db: AsyncSession,
    owner: str,
    batch: Batch,
    *,
    apply: bool,
) -> dict[str, Any]:
    changes = await plan_changes(db, owner, batch.records)
    new_blobs = await check_attachments(db, owner, batch.records, batch.blobs)
    rows = [c.describe() for c in changes]
    plan = checksum([owner, rows])
    result: dict[str, Any] = {"plan": plan, "changes": rows, "applied": False}
    if apply:
        if not batch.plan:
            raise HTTPException(409, "preview_required")
        if batch.plan != plan and any(c.action != "unchanged" for c in changes):
            raise HTTPException(409, "preview_stale")
        result["written"] = await append_changes(
            db, owner, changes, new_blobs, plan, datetime.now(UTC)
        )
        result["applied"] = True
    return result


async def load_blob(db: AsyncSession, owner: str, digest: str) -> Blob:
    value = await db.get(ArchiveBlob, (owner, digest))
    if not value or hashlib.sha256(value.content).hexdigest() != digest:
        raise HTTPException(409, "damaged_archive_file")
    return Blob(digest=digest, content_b64=base64.b64encode(value.content).decode("ascii"))


async def attachment(db: AsyncSession, owner: str, file: FileRequest) -> dict[str, Any]:
    source = await version_for(db, owner, file.key, file.revision)
    if not source or not any(a["digest"] == file.digest for a in source.payload["attachments"]):
        raise HTTPException(404, "archive_file_not_found")
    return (await load_blob(db, owner, file.digest)).model_dump()


async def export_one(db: AsyncSession, owner: str, cursor: Cursor) -> dict[str, Any]:
    version, end = await next_version(db, owner, cursor)
    if not version:
        return {"through": end, "next": None, "snapshot": None}
    record = Record.model_validate(version.payload)
    if checksum(version.payload) != version.digest:
        raise HTTPException(409, "damaged_archive_record")
    blobs = [await load_blob(db, owner, d) for d in sorted({a.digest for a in record.attachments})]
    snapshot = Snapshot(
        position=version.position,
        record=record,
        revision=version.revision,
        recorded_at=version.recorded_at,
        batch=version.batch,
        digest=version.digest,
        blobs=blobs,
    ).model_dump(mode="json")
    return {
        "through": end,
        "next": version.position if version.position < end else None,
        "snapshot": snapshot,
        "seal": checksum(snapshot),
    }


async def restore_one(db: AsyncSession, owner: str, body: Restore) -> dict[str, Any]:
    """Replay in original order. A retry must match the *entire* existing prefix."""
    snapshot = body.snapshot
    if checksum(snapshot.model_dump(mode="json")) != body.seal or (
        checksum(snapshot.record.model_dump(mode="json")) != snapshot.digest
    ):
        raise HTTPException(409, "snapshot_checksum_mismatch")
    if snapshot.recorded_at > datetime.now(UTC):
        raise HTTPException(409, "future_recording")
    last = await last_position(db, owner)
    if snapshot.position <= last:
        stored = await export_one(db, owner, Cursor(after=snapshot.position - 1, through=last))
        if stored["seal"] != body.seal:
            raise HTTPException(409, "restore_target_diverged")
        return {"position": snapshot.position, "action": "unchanged"}
    if snapshot.position != last + 1:
        raise HTTPException(409, "restore_position_gap")
    changes = await plan_changes(db, owner, [snapshot.record])
    if changes[0].revision != snapshot.revision or changes[0].action == "unchanged":
        raise HTTPException(409, "restore_revision_gap")
    blobs = await check_attachments(db, owner, [snapshot.record], snapshot.blobs)
    counts = await append_changes(db, owner, changes, blobs, snapshot.batch, snapshot.recorded_at)
    return {"position": snapshot.position, "action": "restored", "written": counts}
