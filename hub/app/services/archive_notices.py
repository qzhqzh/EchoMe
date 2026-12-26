"""Member inboxes are projections. A member never sees raw ids, owners or evidence."""

import secrets
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.archive import ArchiveNotice as Notice
from app.schemas.archive import Grant, Publish, Read, Record
from app.services.archive_access import active_grants
from app.services.archive_index import matches_trigger, sensitive
from app.services.archive_read import validity
from app.services.archive_write import version_for

_SHAREABLE = {"reported", "verified", "confirmed"}


async def shareable(
    db: AsyncSession,
    owner: str,
    key: str,
    revision: int,
) -> str | None:
    version = await version_for(db, owner, key)
    if not version or version.revision != revision or version.kind not in {"event", "fact"}:
        return None
    label = await validity(db, version, Record.model_validate(version.payload))
    if label not in _SHAREABLE or (version.kind == "fact" and label == "reported"):
        return None
    return label


async def publish(db: AsyncSession, owner: str, body: Publish) -> dict[str, Any]:
    now = datetime.now(UTC)
    if not now < body.expires_at <= now + timedelta(days=90):
        raise HTTPException(422, "notice_requires_limited_lifetime")
    if sensitive(body.summary) or any(sensitive(t) or len(t.strip()) < 2 for t in body.triggers):
        raise HTTPException(422, "notice_content_rejected")
    if not any(
        grant.owner == owner
        and grant.role == "member"
        and grant.actor == body.recipient
        and grant.expires_at >= body.expires_at
        for grant in active_grants()
    ):
        raise HTTPException(409, "recipient_or_lifetime_not_granted")
    if not await shareable(db, owner, body.key, body.revision):
        raise HTTPException(409, "notice_requires_current_evidence")
    previous = await db.scalar(
        select(Notice).where(
            Notice.owner == owner,
            Notice.key == body.key,
            Notice.revision == body.revision,
            Notice.recipient == body.recipient,
            Notice.summary == body.summary,
            Notice.triggers == body.triggers,
            Notice.expires_at == body.expires_at,
        )
    )
    if previous:
        if previous.revoked_at:
            raise HTTPException(409, "notice_was_revoked")
        return {"notice_id": previous.notice_id, "created": False}
    notice_id = secrets.token_hex(32)
    db.add(Notice(owner=owner, notice_id=notice_id, created_at=now, **body.model_dump()))
    return {"notice_id": notice_id, "created": True}


async def revoke(db: AsyncSession, owner: str, notice_id: str) -> dict[str, Any]:
    notice = await db.get(Notice, (owner, notice_id))
    if not notice:
        raise HTTPException(404, "notice_not_found")
    notice.revoked_at = notice.revoked_at or datetime.now(UTC)
    return {"notice_id": notice_id, "revoked_at": notice.revoked_at}


async def acknowledge(db: AsyncSession, grant: Grant, notice_id: str) -> dict[str, Any]:
    notice = await db.scalar(
        select(Notice).where(
            Notice.owner == grant.owner,
            Notice.recipient == grant.actor,
            Notice.notice_id == notice_id,
            Notice.revoked_at.is_(None),
            Notice.fetched_at.is_not(None),
            Notice.expires_at > datetime.now(UTC),
        )
    )
    if not notice or not await shareable(db, grant.owner, notice.key, notice.revision):
        raise HTTPException(404, "notice_not_found")
    notice.acknowledged_at = notice.acknowledged_at or datetime.now(UTC)
    return {"notice_id": notice_id, "acknowledged_at": notice.acknowledged_at}


async def inbox(db: AsyncSession, grant: Grant, request: Read) -> dict[str, Any]:
    now = datetime.now(UTC)
    query = select(Notice).where(
        Notice.owner == grant.owner,
        Notice.recipient == grant.actor,
        Notice.revoked_at.is_(None),
        Notice.expires_at > now,
    )
    if request.unread:
        query = query.where(Notice.acknowledged_at.is_(None))
    notices = await db.stream_scalars(
        query.order_by(Notice.created_at.desc(), Notice.notice_id).execution_options(yield_per=32)
    )
    skip = request.offset
    items: list[dict[str, Any]] = []
    more = False
    try:
        async for n in notices:
            if request.query and not any(matches_trigger(request.query, t) for t in n.triggers):
                continue
            label = await shareable(db, grant.owner, n.key, n.revision)
            if not label:
                continue
            if skip:
                skip -= 1
                continue
            if len(items) == request.limit:
                more = True
                break
            n.fetched_at = n.fetched_at or now
            items.append(
                {
                    "notice_id": n.notice_id,
                    "summary": n.summary,
                    "status": label,
                    "issued_at": n.created_at,
                    "expires_at": n.expires_at,
                    "acknowledged": bool(n.acknowledged_at),
                }
            )
    finally:
        await notices.close()
    return {"items": items, "next_offset": request.offset + request.limit if more else None}


async def receipts(db: AsyncSession, owner: str, request: Read) -> dict[str, Any]:
    query = select(Notice).where(Notice.owner == owner)
    if request.key:
        query = query.where(Notice.key == request.key)
    rows = (
        await db.scalars(
            query.order_by(Notice.created_at.desc(), Notice.notice_id)
            .offset(request.offset)
            .limit(request.limit + 1)
        )
    ).all()
    active = {g.actor for g in active_grants() if g.owner == owner and g.role == "member"}
    items = []
    for n in rows[: request.limit]:
        available = bool(
            n.recipient in active
            and not n.revoked_at
            and n.expires_at > datetime.now(UTC)
            and await shareable(db, owner, n.key, n.revision)
        )
        items.append(
            {
                "key": n.key,
                "revision": n.revision,
                "notice_id": n.notice_id,
                "recipient": n.recipient,
                "available": available,
                "created_at": n.created_at,
                "fetched_at": n.fetched_at,
                "acknowledged_at": n.acknowledged_at,
                "expires_at": n.expires_at,
                "revoked_at": n.revoked_at,
            }
        )
    return {
        "items": items,
        "next_offset": request.offset + request.limit if len(rows) > request.limit else None,
    }
