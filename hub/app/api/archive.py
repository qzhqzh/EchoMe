"""Private read, ingestion and transfer surface. Never reuse a Hub or MCP identity."""

import logging
from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import database
from app.models.archive import ArchiveAudit
from app.schemas.archive import Batch, Cursor, FileRequest, Grant, NoticeRef, Publish, Read, Restore
from app.services import archive_notices as notices
from app.services import archive_read as reads
from app.services import archive_write as writes
from app.services.archive_access import permitted, principal
from app.services.archive_index import reindex
from app.services.archive_search import recall, timeline

router = APIRouter(prefix="/archive", tags=["archive"])
logger = logging.getLogger("archive")
Operation = Literal[
    "read",
    "preview",
    "apply",
    "attachment",
    "publish",
    "ack",
    "revoke",
    "export",
    "restore",
    "reindex",
]
_HEADERS = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
_LIMIT = 12 * 1024 * 1024


async def read(db: AsyncSession, actor: Grant, body: Read) -> dict[str, Any]:
    owner = actor.owner
    if body.action == "inbox":
        permitted(actor, "member")
        return await notices.inbox(db, actor, body)
    permitted(actor, "owner", "reader")
    if body.action == "state":
        return await reads.state(db, owner, body.state_key or "", body.as_of, body.known_at)
    if body.action == "recall":
        return await recall(db, owner, body)
    if body.action == "timeline":
        return await timeline(db, owner, body)
    if body.action == "get":
        return await reads.get_record(db, owner, body)
    if body.action == "history":
        return await reads.history(db, owner, body)
    if body.action == "browse":
        return await reads.browse(db, owner, body)
    permitted(actor, "owner")
    if body.action == "receipts":
        return await notices.receipts(db, owner, body)
    if body.action == "audit":
        return await reads.audit(db, owner, body)
    return await reads.status(db, owner)


async def execute(
    db: AsyncSession,
    actor: Grant,
    operation: Operation,
    data: bytes,
) -> tuple[str, dict[str, Any]]:
    owner = actor.owner
    if operation == "read":
        request = Read.model_validate_json(data)
        return request.action, await read(db, actor, request)
    if operation == "ack":
        result = await notices.acknowledge(db, actor, NoticeRef.model_validate_json(data).notice_id)
    elif operation == "attachment":
        result = await writes.attachment(db, owner, FileRequest.model_validate_json(data))
    elif operation in ("preview", "apply"):
        result = await writes.ingest(
            db, owner, Batch.model_validate_json(data), apply=operation == "apply"
        )
    elif operation == "publish":
        result = await notices.publish(db, owner, Publish.model_validate_json(data))
    elif operation == "revoke":
        result = await notices.revoke(db, owner, NoticeRef.model_validate_json(data).notice_id)
    elif operation == "export":
        result = await writes.export_one(db, owner, Cursor.model_validate_json(data))
    elif operation == "restore":
        result = await writes.restore_one(db, owner, Restore.model_validate_json(data))
    else:
        result = await reindex(db, owner, Cursor.model_validate_json(data))
    return operation, result


async def bounded_body(request: Request, operation: Operation) -> bytes:
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "json_required")
    maximum = _LIMIT if operation in {"preview", "apply", "restore"} else 32_768
    raw = bytearray()
    async for part in request.stream():
        if len(raw) + len(part) > maximum:
            raise HTTPException(413, "archive_request_too_large")
        raw.extend(part)
    if b"\\u0000" in raw:
        raise HTTPException(422, "invalid_archive_character")
    return bytes(raw)


@router.post("/{operation}")
async def archive(operation: Operation, request: Request) -> JSONResponse:
    # Authenticate before loading or validating the body. Keep Pydantic input,
    # SQL parameters, payloads and query strings out of errors and logs.
    try:
        authorization = request.headers.get("authorization", "")
        actor = principal(authorization)
        if operation == "ack":
            permitted(actor, "member")
        elif operation != "read":
            permitted(actor, "owner")
        data = await bounded_body(request, operation)
        async with database.async_session_factory() as db, db.begin():
            shared = operation in {"read", "attachment", "export"} and actor.role != "member"
            lock = func.pg_advisory_xact_lock_shared if shared else func.pg_advisory_xact_lock
            await db.execute(select(lock(func.hashtextextended("archive/" + actor.owner, 0))))
            action, result = await execute(db, actor, operation, data)
            db.add(
                ArchiveAudit(
                    owner=actor.owner, actor=actor.actor, action=action, at=datetime.now(UTC)
                )
            )
            response = JSONResponse(
                jsonable_encoder(
                    {
                        "archive": "echome.archive.v1",
                        "action": action,
                        "data": result,
                        "evidence_only": True,
                    }
                ),
                headers=_HEADERS,
            )
            if principal(authorization) != actor:
                raise HTTPException(403, "archive_not_authorized")
        return response
    except HTTPException as exc:
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=_HEADERS)
    except ValidationError as exc:
        errors = exc.errors(include_input=False, include_context=False, include_url=False)
        return JSONResponse(
            {"detail": "invalid_archive_input", "errors": [e["type"] for e in errors[:5]]},
            status_code=422,
            headers=_HEADERS,
        )
    except ValueError:
        return JSONResponse(
            {"detail": "invalid_archive_payload"}, status_code=422, headers=_HEADERS
        )
    except Exception as exc:
        logger.error("Archive transaction failed: %s", type(exc).__name__)
        return JSONResponse({"detail": "archive_unavailable"}, status_code=503, headers=_HEADERS)
