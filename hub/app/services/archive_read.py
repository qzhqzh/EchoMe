"""Directory views and traceable facts over one owner-scoped ledger."""

from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException
from sqlalchemy import ColumnElement, exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, undefer

from app.models.archive import ArchiveAudit
from app.models.archive import ArchivePassage as Passage
from app.models.archive import ArchiveVersion as Version
from app.schemas.archive import Read, Record
from app.services.archive_index import entry_list
from app.services.archive_write import version_for


def tip_at(known: datetime | None) -> ColumnElement[bool]:
    if known is None:
        return Version.latest.is_(True)
    other = aliased(Version)
    return (Version.recorded_at <= known) & ~exists().where(
        other.owner == Version.owner,
        other.key == Version.key,
        other.revision > Version.revision,
        other.recorded_at <= known,
    )


def view_filters(owner: str, request: Read, *, passages: bool = False) -> list[ColumnElement[bool]]:
    conditions = [Version.owner == owner, tip_at(None)]
    if request.kind:
        conditions.append(Version.kind == request.kind)
    if request.key:
        conditions.append(Version.key == request.key)
    if request.action == "browse" and request.query:
        conditions.append(func.strpos(func.lower(Version.title), request.query.lower()) > 0)
    facets = {k: v for k, v in request.labels.model_dump().items() if v}
    if facets:
        conditions.append(Version.labels.contains(facets))
    if request.unassigned:
        conditions.append(func.jsonb_array_length(Version.labels["projects"]) == 0)
    timestamp = Passage.at if passages else Version.occurred_at
    if request.after:
        conditions.append(timestamp >= request.after)
    if request.before:
        conditions.append(timestamp < request.before)
    if passages:
        if request.role:
            conditions.append(Passage.role == request.role)
        if request.author:
            conditions.append(Passage.author == request.author)
    return conditions


def card(v: Version) -> dict[str, Any]:
    return {
        "key": v.key,
        "revision": v.revision,
        "kind": v.kind,
        "title": v.title,
        "labels": v.labels,
        "state_key": v.state_key,
        "occurred_at": v.occurred_at,
        "recorded_at": v.recorded_at,
        "latest_revision": v.latest,
    }


async def coverage(db: AsyncSession, owner: str, request: Read) -> dict[str, Any]:
    """Presence in snapshots never implies a live or exhaustive connection."""
    result: dict[str, Any] = {"scope": "indexed_snapshots_only"}
    if request.expected_sources:
        have = set(
            (
                await db.scalars(
                    select(Version.kind)
                    .distinct()
                    .where(
                        Version.owner == owner,
                        Version.latest,
                        Version.kind.in_(request.expected_sources),
                    )
                )
            ).all()
        )
        missing = sorted(set(request.expected_sources) - have)
        result.update(present=sorted(have), missing=missing, partial=bool(missing))
    return result


async def evidence_changed(
    db: AsyncSession,
    owner: str,
    record: Record,
    known: datetime | None = None,
) -> bool:
    if not record.evidence:
        return False
    refs = {ref.key: ref.revision for ref in record.evidence}
    source_tips = (
        await db.execute(
            select(Version.key, Version.revision).where(
                Version.owner == owner, Version.key.in_(list(refs)), tip_at(known)
            )
        )
    ).all()
    return refs != {key: revision for key, revision in source_tips}


async def state(
    db: AsyncSession,
    owner: str,
    state_key: str,
    as_of: datetime | None = None,
    known_at: datetime | None = None,
) -> dict[str, Any]:
    """Use effective time, then knowledge time. Never resurrect an older state by filtering
    out a later disputed, expired or unsupported claim before finding the frontier.
    """
    now = datetime.now(UTC)
    when = as_of or now
    if known_at and known_at > now:
        raise HTTPException(422, "knowledge_time_in_future")
    query = (
        select(Version)
        .options(undefer(Version.payload))
        .where(
            Version.owner == owner,
            Version.state_key == state_key,
            tip_at(known_at),
            Version.occurred_at <= when,
        )
        .order_by(Version.occurred_at.desc(), Version.position.desc())
        .limit(6)
    )
    latest = (await db.scalars(query)).all()
    result: dict[str, Any] = {
        "state_key": state_key,
        "as_of": when,
        "known_at": known_at or now,
        "status": "unknown",
        "current": None,
    }
    if not latest:
        return result
    frontier = [v for v in latest if v.occurred_at == latest[0].occurred_at]
    if len(frontier) > 1:
        result.update(
            status="conflict", candidates=[card(v) for v in frontier[:5]], more=len(frontier) > 5
        )
        return result
    version = frontier[0]
    record = Record.model_validate(version.payload)
    result["candidate"] = {**card(version), "status": record.status, "until": record.until}
    if record.until and record.until <= when:
        result["status"] = "expired"
    elif await evidence_changed(db, owner, record, known_at):
        result["status"] = "evidence_changed"
    elif record.status not in {"confirmed", "verified"}:
        result["status"] = record.status
    else:
        result.update(
            status=record.status,
            current={
                "summary": record.summary,
                "key": version.key,
                "revision": version.revision,
                "evidence": [e.model_dump() for e in record.evidence],
                "unknowns": record.unknowns,
            },
        )
    return result


async def validity(
    db: AsyncSession,
    version: Version,
    record: Record,
) -> str:
    if not version.latest:
        return "historical_revision"
    if record.state_key:
        value = await state(db, version.owner, record.state_key)
        current = value["current"]
        if current:
            return str(value["status"]) if current["key"] == version.key else "superseded"
        if value.get("candidate", {}).get("key") not in (None, version.key):
            return "superseded"
        return str(value["status"])
    if await evidence_changed(db, version.owner, record):
        return "evidence_changed"
    if record.occurred_at > datetime.now(UTC):
        return "future"
    if record.until and record.until <= datetime.now(UTC):
        return "ended"
    return record.status or "source_only"


async def get_record(db: AsyncSession, owner: str, request: Read) -> dict[str, Any]:
    version = await version_for(db, owner, request.key or "", request.revision)
    if not version:
        raise HTTPException(404, "archive_record_not_found")
    record = Record.model_validate(version.payload)
    entries = entry_list(record)
    index = next(
        (i for i, e in enumerate(entries) if not request.entry or e.id == request.entry), None
    )
    if index is None:
        raise HTTPException(404, "archive_entry_not_found")
    focus = entries[index]
    start = request.offset
    if start >= len(focus.text):
        raise HTTPException(422, "archive_offset_out_of_range")
    end = min(len(focus.text), start + 4096)
    adjacent = [
        {**e.model_dump(exclude={"text"}), "snippet": e.text[:240], "truncated": len(e.text) > 240}
        for e in entries[max(index - request.surrounding, 0) : index + request.surrounding + 1]
        if e.id != focus.id
    ]
    # Backlinks point to an explicit evidence version, never to a similarly named file.
    backlinks = (
        await db.scalars(
            select(Version)
            .where(
                Version.owner == owner,
                Version.latest,
                Version.sources.contains([version.key]),
                Version.payload["evidence"].contains(
                    [{"key": version.key, "revision": version.revision, "entry": focus.id}]
                ),
            )
            .order_by(Version.occurred_at.desc())
            .limit(11)
        )
    ).all()
    return {
        **card(version),
        **record.model_dump(exclude={"entries", "summary"}),
        "validity": await validity(db, version, record),
        "digest": version.digest,
        "entry": {**focus.model_dump(), "text": focus.text[start:end]},
        "offset": start,
        "next_offset": end if end < len(focus.text) else None,
        "previous_entry": entries[index - 1].id if index else None,
        "next_entry": entries[index + 1].id if index + 1 < len(entries) else None,
        "surrounding": adjacent,
        "entry_count": len(entries),
        "related": [card(v) for v in backlinks[:10]],
        "more_related": len(backlinks) > 10,
    }


async def browse(db: AsyncSession, owner: str, request: Read) -> dict[str, Any]:
    filters = view_filters(owner, request)
    result: dict[str, Any] = {"coverage": await coverage(db, owner, request)}
    if request.facet:
        field = request.facet
        if field == "kind":
            value = Version.kind.label("facet")
        elif field == "month":
            value = func.to_char(func.timezone("UTC", Version.occurred_at), "YYYY-MM").label(
                "facet"
            )
        else:
            value = func.jsonb_array_elements_text(Version.labels[field]).label("facet")
        values = select(Version.key, value).where(*filters).subquery()
        count = func.count(func.distinct(values.c.key))
        rows = (
            await db.execute(
                select(values.c.facet, count)
                .group_by(values.c.facet)
                .order_by(count.desc(), values.c.facet)
                .offset(request.offset)
                .limit(request.limit + 1)
            )
        ).all()
        result["items"] = [{"value": k, "count": n} for k, n in rows[: request.limit]]
        more = len(rows) > request.limit
    else:
        order = Version.occurred_at
        query = (
            select(Version)
            .where(*filters)
            .order_by(order.asc() if request.order == "oldest" else order.desc(), Version.key)
            .offset(request.offset)
            .limit(request.limit + 1)
        )
        versions = (await db.scalars(query)).all()
        result["items"] = [card(row) for row in versions[: request.limit]]
        more = len(versions) > request.limit
    result["next_offset"] = request.offset + request.limit if more else None
    return result


async def history(db: AsyncSession, owner: str, request: Read) -> dict[str, Any]:
    versions = (
        await db.scalars(
            select(Version)
            .where(Version.owner == owner, Version.key == request.key)
            .order_by(Version.revision.desc())
            .offset(request.offset)
            .limit(request.limit + 1)
        )
    ).all()
    return {
        "items": [
            {**card(v), "digest": v.digest, "batch": v.batch} for v in versions[: request.limit]
        ],
        "next_offset": request.offset + request.limit if len(versions) > request.limit else None,
    }


async def audit(db: AsyncSession, owner: str, request: Read) -> dict[str, Any]:
    rows = (
        await db.scalars(
            select(ArchiveAudit)
            .where(ArchiveAudit.owner == owner)
            .order_by(ArchiveAudit.id.desc())
            .offset(request.offset)
            .limit(request.limit)
        )
    ).all()
    return {"items": [{"at": row.at, "actor": row.actor, "action": row.action} for row in rows]}


async def status(db: AsyncSession, owner: str) -> dict[str, Any]:
    versions = (
        await db.execute(
            select(Version.kind, func.count())
            .where(Version.owner == owner, Version.latest)
            .group_by(Version.kind)
        )
    ).all()
    passages, embedded = (
        await db.execute(
            select(func.count(), func.count(Passage.embedding)).where(Passage.owner == owner)
        )
    ).one()
    return {
        "records": dict((kind, n) for kind, n in versions),
        "passages": passages,
        "vectors": embedded,
        "versions": await db.scalar(select(func.count()).where(Version.owner == owner)),
    }
