"""Unified context retrieval and runtime diagnostics."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Coroutine
from time import perf_counter
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api.project_knowledge import project_preflight
from app.core.auth import verify_token
from app.core.config import settings
from app.core.database import async_session_factory, get_session
from app.models.project_knowledge import ContextRun
from app.schemas.context_runtime import ContextDiscoveryRequest, UnifiedContextRequest
from app.schemas.project_knowledge import ProjectContextRequest, ProjectPreflightRequest
from app.services.content_safety import find_sensitive_content
from app.services.context_compiler import compile_project_context
from app.services.context_completion import completion_contract
from app.services.context_discovery import build_discovery
from app.services.context_output import (
    MEMORY_INDEX_NOTICE,
    account_output,
    content_tokens,
    context_output,
    memory_reference,
)
from app.services.context_policy import apply_context_policy, record_policy_diagnostic_overhead
from app.services.discovery_query import explicit_recall_requested
from app.services.knowledge_context import discover_knowledge_refs
from app.services.memory_retrieval import retrieve_memories
from app.services.project_identity import ProjectDiscovery, discover_projects
from app.services.token_counter import count_tokens

logger = logging.getLogger(__name__)
KNOWLEDGE_STATEMENT_TIMEOUT_MS = 500


class RuntimeContractRoute(APIRoute):
    """Apply echome.error.v1 before endpoint dependencies or validation finish."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        original = super().get_route_handler()

        async def contract_handler(request: Request) -> Response:
            request_id = request.headers.get("x-request-id") or str(uuid.uuid4())
            try:
                return await original(request)
            except RequestValidationError as exc:
                error = HTTPException(status_code=422, detail=exc.errors())
                return _runtime_error_response(error, request_id)
            except Exception as exc:
                return _runtime_error_response(exc, request_id)

        return contract_handler


router = APIRouter(
    prefix="/context",
    tags=["context-runtime"],
    route_class=RuntimeContractRoute,
)


def _runtime_route(body: UnifiedContextRequest) -> str:
    if body.mode == "personal" or (body.mode == "auto" and not _request_project_hints(body)):
        return "personal"
    if body.mode == "temporal":
        return "temporal"
    if body.mode == "impact" or (body.mode == "auto" and body.changed_paths):
        return "impact"
    return "project"


def _request_project_hints(body: UnifiedContextRequest) -> list[str]:
    values = ([body.project_hint] if body.project_hint else []) + body.project_hints
    return list(dict.fromkeys(value.strip() for value in values if value and value.strip()))


def _runtime_error_code(exc: Exception) -> str:
    if isinstance(exc, StarletteHTTPException):
        return {
            401: "AUTH_FAILED",
            403: "AUTH_FORBIDDEN",
            404: "PROJECT_NOT_FOUND",
            409: "PROJECT_AMBIGUOUS",
            422: "INVALID_REQUEST",
        }.get(exc.status_code, "HUB_REQUEST_FAILED")
    return "CONTEXT_RUNTIME_FAILED"


def _runtime_error_response(exc: Exception, request_id: str) -> JSONResponse:
    status_code = exc.status_code if isinstance(exc, StarletteHTTPException) else 500
    detail = (
        exc.detail
        if isinstance(exc, StarletteHTTPException)
        else str(exc) or exc.__class__.__name__
    )
    if isinstance(detail, str):
        message = detail
    elif isinstance(detail, dict):
        message = str(detail.get("message") or detail)
    else:
        message = str(detail)
    retryable = status_code == 429 or status_code >= 500
    return JSONResponse(
        status_code=status_code,
        content={
            "schema_version": "echome.error.v1",
            "error": {
                "code": _runtime_error_code(exc),
                "message": message,
                "retryable": retryable,
                "request_id": request_id,
                "degraded": status_code >= 500,
                "suggested_action": (
                    "Retry later or use an eligible encrypted read-only cache."
                    if retryable
                    else "Check the project hint, request, and authentication."
                ),
            },
        },
    )


async def _record_failed_context(
    body: UnifiedContextRequest,
    user_id: str,
    request_id: str,
    route: str,
    exc: Exception,
    project_id: str | None = None,
) -> None:
    """Persist a failure outside the request transaction without masking it."""
    if not body.record_run:
        return
    try:
        async with async_session_factory() as audit_session:
            run_mode = route if route in {"personal", "impact", "temporal"} else "local"
            audit_session.add(
                ContextRun(
                    user_id=user_id,
                    project_id=project_id,
                    query=body.task,
                    mode=run_mode,
                    changed_paths=body.changed_paths,
                    token_budget=body.token_budget,
                    candidates={},
                    selected={},
                    trace={
                        "failure_stage": route,
                        "project_hint": body.project_hint,
                        "project_hints": body.project_hints,
                    },
                    status="failed",
                    request_id=request_id,
                    client=body.client,
                    client_version=body.client_version,
                    route=route,
                    error_code=_runtime_error_code(exc),
                )
            )
            await audit_session.commit()
    except Exception:
        logger.exception("Could not persist failed ContextRun %s", request_id)


def _answerability(context: dict[str, Any]) -> str:
    if context.get("conflicts"):
        return "conflicted"
    unknowns = context.get("unknowns") or []
    if unknowns and not any(
        context.get(key) for key in ("constraints", "memories", "evidence", "artifacts")
    ):
        return "insufficient_evidence"
    if unknowns:
        return "partial"
    return "supported"


def _recommended_actions(context: dict[str, Any]) -> list[str]:
    actions: list[str] = []
    if context.get("conflicts"):
        actions.append("Inspect the conflicting evidence before acting.")
    if context.get("stale_warnings"):
        actions.append("Verify stale evidence against the current artifact revision.")
    if context.get("unknowns"):
        actions.append("Treat unknowns as unresolved; do not infer missing facts.")
    return actions


async def _personal_context(
    session: AsyncSession,
    body: UnifiedContextRequest,
    user_id: str,
    request_id: str,
) -> dict[str, Any]:
    retrieval = await retrieve_memories(
        session,
        user_id=user_id,
        query=body.task,
        limit=body.limit,
        global_only=True,
    )
    selected = [item.memory for item in retrieval.items]
    payloads = [
        {
            "id": str(item.id),
            "title": item.title,
            "content": item.content,
            "type": item.type,
            "layer": item.layer,
            "status": item.status,
            "tags": item.tags,
            "updated_at": item.updated_at.isoformat(),
        }
        for item in selected
    ]
    context: dict[str, Any] = {
        "schema_version": "echome.context.v1",
        "scope": "personal",
        "project": None,
        "task": body.task,
        "mode": "personal",
        "constraints": [],
        "memories": payloads,
        "artifacts": [],
        "evidence": [],
        "conflicts": [],
        "stale_warnings": [],
        "unknowns": [] if payloads else ["No supported personal memory matched the task."],
        "token_budget": body.token_budget,
        "token_used": count_tokens(str(payloads)),
        "retrieval_trace": {
            **retrieval.trace,
            "selected_count": len(payloads),
            "candidate_counts": {"memories": retrieval.total_candidates},
        },
    }
    await apply_context_policy(
        session,
        user_id=user_id,
        context=context,
        requested_mode=body.policy_mode,
        enforce_enabled=settings.context_policy_enforce_enabled,
        persist_assessments=body.record_run,
        query_mode="personal",
        valid_at=body.valid_at,
    )
    # Assess before packing so references cannot expose a policy-withheld memory.
    # Preserve hard rules; compact output will return an explicit budget error
    # when the complete mandatory envelope cannot fit.
    candidates = context["memories"]
    protected = {
        item["id"]
        for item in candidates
        if item.get("type") == "guardrail" or item.get("layer") == "L0"
    }
    retained_ids = set(protected)
    source_payloads = {
        item["id"]: {
            key: value for key, value in item.items() if key not in {"reliability", "intervention"}
        }
        for item in candidates
    }
    for item in candidates:
        if item["id"] in retained_ids:
            continue
        trial_ids = retained_ids | {item["id"]}
        trial = [source_payloads[row["id"]] for row in candidates if row["id"] in trial_ids]
        if count_tokens(str(trial)) <= body.token_budget:
            retained_ids = trial_ids
    context["memories"] = [item for item in candidates if item["id"] in retained_ids]
    context["token_used"] = count_tokens(
        str([source_payloads[item["id"]] for item in context["memories"]])
    )
    omitted = [item for item in candidates if item["id"] not in retained_ids]
    if omitted and retained_ids == protected:
        context["memory_index"] = [memory_reference(item) for item in omitted]
        context["unknowns"].append(MEMORY_INDEX_NOTICE)
    if omitted:
        context["retrieval_trace"]["budget_omitted_memory_ids"] = [
            item["id"] for item in omitted
        ]
    record_policy_diagnostic_overhead(context)
    context["retrieval_trace"]["selected_count"] = len(context["memories"])
    if not context["memories"] and not context["unknowns"]:
        context["unknowns"].append("No supported personal memory matched the task.")
    if body.record_run:
        run = ContextRun(
            user_id=user_id,
            project_id=None,
            query=body.task,
            mode="personal",
            changed_paths=[],
            token_budget=body.token_budget,
            token_used=context["token_used"],
            candidates={"memories": retrieval.total_candidates},
            selected={"memories": [item["id"] for item in context["memories"]]},
            trace=context["retrieval_trace"],
            request_id=request_id,
            client=body.client,
            client_version=body.client_version,
            route="personal",
        )
        session.add(run)
        await session.flush()
        context["context_run_id"] = str(run.id)
        context["completion_contract"] = completion_contract(str(run.id))
    return context


async def _project_resolution_context(
    session: AsyncSession,
    body: UnifiedContextRequest,
    user_id: str,
    request_id: str,
    route: str,
    discovery: ProjectDiscovery,
) -> dict[str, Any]:
    """Return a non-terminal recovery envelope instead of a Project not found error."""
    resolution = discovery.payload()
    candidate_ids = [candidate.project.id for candidate in discovery.candidates]
    raw_next_actions = resolution.get("next_actions")
    next_actions = raw_next_actions if isinstance(raw_next_actions, list) else []
    if discovery.status == "not_found":
        unknown = "No existing canonical project matched the supplied hints."
    elif discovery.status == "ambiguous":
        unknown = "More than one canonical project is plausible; explicit selection is required."
    else:
        unknown = "A possible canonical project was found; explicit confirmation is required."
    if body.record_run:
        session.add(
            ContextRun(
                user_id=user_id,
                project_id=None,
                query=body.task,
                mode=route if route in {"impact", "temporal"} else "local",
                changed_paths=body.changed_paths,
                token_budget=body.token_budget,
                candidates={"projects": candidate_ids},
                selected={},
                trace={"project_resolution": resolution},
                status="failed",
                request_id=request_id,
                client=body.client,
                client_version=body.client_version,
                route=route,
                error_code="PROJECT_RESOLUTION_REQUIRED",
            )
        )
        await session.flush()
    return {
        "schema_version": "echome.context.v1",
        "scope": "project_resolution",
        "project": None,
        "task": body.task,
        "mode": route,
        "constraints": [],
        "memories": [],
        "artifacts": [],
        "evidence": [],
        "conflicts": [],
        "stale_warnings": [],
        "unknowns": [unknown],
        "token_budget": body.token_budget,
        "token_used": 0,
        "retrieval_trace": {
            "strategy": "deterministic_project_discovery",
            "candidate_counts": {"projects": len(candidate_ids)},
            "selected_count": 0,
        },
        "preflight": None,
        "answerability": "insufficient_evidence",
        "recommended_actions": [
            str(action["description"])
            for action in next_actions
            if isinstance(action, dict) and action.get("description")
        ],
        "resolution": None,
        "project_resolution": resolution,
        "runtime": {
            "request_id": request_id,
            "route": route,
            "degraded": False,
            "fallback": None,
            "resolution_required": True,
        },
    }


async def _build_unified_context(
    body: UnifiedContextRequest,
    session: AsyncSession = Depends(get_session),
    user_id: str = Depends(verify_token),
    audit: dict[str, str | None] | None = None,
) -> dict[str, Any]:
    """Return one evidence-first context envelope for personal or project work."""
    started = perf_counter()
    request_id = body.request_id or str(uuid.uuid4())
    project_hints = _request_project_hints(body)
    if body.mode == "personal" or (body.mode == "auto" and not project_hints):
        context = await _personal_context(session, body, user_id, request_id)
        route = "personal"
        resolution = None
        project_resolution = None
        preflight = None
    else:
        route = (
            "temporal"
            if body.mode == "temporal"
            else "impact"
            if body.mode == "impact" or (body.mode == "auto" and body.changed_paths)
            else "project"
        )
        discovery = await discover_projects(session, user_id, project_hints)
        if discovery.resolution is None:
            if body.mode == "auto":
                # An inferred repository hint is not a prerequisite for using
                # personal memory. Never select a plausible project implicitly
                # or turn this read into project creation/confirmation work.
                context = await _personal_context(session, body, user_id, request_id)
                context["retrieval_trace"]["project_resolution"] = {
                    key: value
                    for key, value in discovery.payload().items()
                    if key not in {"next_actions", "create_proposal", "requires_confirmation"}
                }
                context["retrieval_trace"]["requested_route"] = route
                context["unknowns"].append(
                    "Project scope is unresolved; only globally scoped memory was retrieved. "
                    "Continue the task using current evidence."
                )
                return {
                    **context,
                    "preflight": None,
                    "answerability": _answerability(context),
                    "recommended_actions": [],
                    "resolution": None,
                    "project_resolution": {
                        "status": discovery.status,
                        "auto_resolved": False,
                        "project_context_available": False,
                        "requires_confirmation": False,
                    },
                    "runtime": {
                        "request_id": request_id,
                        "route": "personal",
                        "degraded": True,
                        "fallback": "personal_unresolved_project",
                        "resolution_required": False,
                        "latency_ms": round((perf_counter() - started) * 1000, 2),
                    },
                }
            unresolved = await _project_resolution_context(
                session,
                body,
                user_id,
                request_id,
                route,
                discovery,
            )
            unresolved["runtime"]["latency_ms"] = round(
                (perf_counter() - started) * 1000,
                2,
            )
            return unresolved
        resolution_result = discovery.resolution
        project = resolution_result.project
        if audit is not None:
            audit["project_id"] = project.id
        compiler_mode = (
            "overview" if route == "temporal" else "impact" if route == "impact" else "local"
        )
        context = await compile_project_context(
            session,
            project,
            ProjectContextRequest(
                project_id=project.id,
                task=body.task,
                changed_paths=body.changed_paths,
                mode=compiler_mode,
                token_budget=body.token_budget,
                limit=body.limit,
                as_of=body.as_of,
                valid_at=body.valid_at,
                record_run=body.record_run,
                request_id=request_id,
                client=body.client,
                client_version=body.client_version,
                route=route,
                policy_mode=body.policy_mode,
            ),
            user_id,
        )
        context["schema_version"] = "echome.context.v1"
        context["scope"] = "project"
        resolution = resolution_result.payload(
            discovery.candidates[0].matched_hints[0]
            if discovery.candidates and discovery.candidates[0].matched_hints
            else project_hints[0]
        )
        project_resolution = discovery.payload()
        preflight = await project_preflight(
            ProjectPreflightRequest(
                project_id=project.id,
                task=body.task,
                changed_paths=body.changed_paths,
                limit=body.limit,
            ),
            session,
            user_id,
        )
    return {
        **context,
        "preflight": preflight,
        "answerability": _answerability(context),
        "recommended_actions": _recommended_actions(context),
        "resolution": resolution,
        "project_resolution": project_resolution,
        "runtime": {
            "request_id": request_id,
            "route": route,
            "degraded": False,
            "fallback": None,
            "latency_ms": round((perf_counter() - started) * 1000, 2),
        },
    }


async def _append_knowledge_refs(
    context: dict[str, Any],
    body: UnifiedContextRequest,
    session: AsyncSession,
    user_id: str,
    *,
    discovery: bool = False,
) -> None:
    """Add bounded discovery references without changing the authoritative pack."""
    if context.get("scope") not in {"personal", "project"}:
        return
    if body.mode == "temporal" or body.as_of is not None or body.valid_at is not None:
        # The discovery index currently exposes latest revisions only.
        context.setdefault("retrieval_trace", {})["knowledge_lookup"] = {
            "status": "skipped",
            "reason": "historical_request",
        }
        return
    started = perf_counter()
    trace: dict[str, Any]
    try:
        async with session.begin_nested():
            # Let PostgreSQL cancel a slow statement. Cancelling asyncpg with
            # asyncio.timeout invalidates the connection and loses the outer
            # transaction even if AsyncSession.is_active still reports True.
            previous_timeout = int(await session.scalar(text(
                "SELECT setting FROM pg_settings WHERE name = 'statement_timeout'"
            )))
            timeout_ms = min(
                previous_timeout or KNOWLEDGE_STATEMENT_TIMEOUT_MS,
                KNOWLEDGE_STATEMENT_TIMEOUT_MS,
            )
            changed_timeout = timeout_ms != previous_timeout
            if changed_timeout:
                await session.execute(
                    text("SELECT set_config('statement_timeout', :value, true)"),
                    {"value": str(timeout_ms)},
                )
            refs = await discover_knowledge_refs(
                session,
                user_id=user_id,
                query=body.task,
                project_id=(context.get("project") or {}).get("id"),
                limit=4,
                **({"discovery": True} if discovery else {}),
            )
            if changed_timeout:
                # ROLLBACK TO SAVEPOINT restores SET LOCAL on failure. On the
                # success path restore explicitly before releasing the savepoint.
                await session.execute(
                    text("SELECT set_config('statement_timeout', :value, true)"),
                    {"value": str(previous_timeout)},
                )
        if refs:
            context["knowledge_refs"] = refs
        trace = {"status": "completed", "candidate_count": len(refs)}
    except (SQLAlchemyError, TimeoutError) as exc:
        # A failed savepoint can be isolated; a failed outer transaction cannot.
        # Programming errors deliberately propagate to normal runtime diagnostics.
        if not session.is_active or getattr(exc, "connection_invalidated", False):
            raise
        trace = {
            "status": "unavailable",
            "reason": (
                "timeout"
                if isinstance(exc, TimeoutError)
                or getattr(getattr(exc, "orig", None), "sqlstate", None) == "57014"
                else "database_error"
            ),
        }
        context.setdefault("unknowns", []).append(
            "Knowledge references are unavailable; continue with current evidence."
        )
        context["answerability"] = _answerability(context)
    trace["latency_ms"] = round((perf_counter() - started) * 1000, 2)
    context.setdefault("retrieval_trace", {})["knowledge_lookup"] = trace


@router.post("/discovery", response_model=None)
async def get_context_discovery(
    body: ContextDiscoveryRequest,
    session: AsyncSession = Depends(get_session),
    user_id: str = Depends(verify_token),
) -> dict[str, Any]:
    """Read an index without preflight, full rules, context runs or outcome writes."""
    if find_sensitive_content(body.task):
        return {
            "schema_version": "echome.error.v1",
            "error": {"code": "SENSITIVE_DISCOVERY_INPUT", "retryable": False},
        }
    context = await build_discovery(session, body, user_id)
    await _append_knowledge_refs(
        context, UnifiedContextRequest(task=body.task, mode="personal", record_run=False),
        session, user_id, discovery=not explicit_recall_requested(body.task),
    )
    trace = context.pop("retrieval_trace", {})
    context["runtime"] = {
        "read_only": True, "record_run": False,
        "recall_mode": "explicit" if explicit_recall_requested(body.task) else "automatic",
        "vector_available": trace.get("vector_available", False),
        "knowledge_lookup": trace.get("knowledge_lookup", {}).get("status"),
    }
    if body.adaptive_limit is not None and context["runtime"]["recall_mode"] == "automatic":
        context["runtime"]["adaptive_limit"] = body.adaptive_limit
    # Drop only entire optional references, never source text or hard rules.
    output = account_output(context, body.max_output_tokens)
    # An optional related memory must not displace a knowledge reference.
    for key, keep in (("memory_index", body.limit), ("knowledge_refs", 0), ("memory_index", 0)):
        while (
            output["output_usage"]["tokens_upper_bound"] > body.max_output_tokens
            and len(output[key]) > keep
        ):
            output[key].pop()
            output.setdefault("omitted_counts", {})[key] = (
                output.get("omitted_counts", {}).get(key, 0) + 1
            )
            account_output(output, body.max_output_tokens)
    if output["output_usage"]["tokens_upper_bound"] > body.max_output_tokens:
        return {
            "schema_version": "echome.error.v1",
            "error": {"code": "OUTPUT_BUDGET_TOO_SMALL", "retryable": False},
        }
    return output


@router.post("", response_model=None)
async def get_unified_context(
    body: UnifiedContextRequest,
    session: AsyncSession = Depends(get_session),
    user_id: str = Depends(verify_token),
) -> dict[str, Any] | JSONResponse:
    """Return one evidence-first context envelope and audit failed attempts."""
    request_id = body.request_id or str(uuid.uuid4())
    body.request_id = request_id
    if find_sensitive_content(body.task):
        body.record_run = False
    route = _runtime_route(body)
    audit: dict[str, str | None] = {"project_id": None}
    started = perf_counter()
    try:
        context = await _build_unified_context(body, session, user_id, audit)
        await _append_knowledge_refs(context, body, session, user_id)
        context.setdefault("runtime", {})["latency_ms"] = round(
            (perf_counter() - started) * 1000, 2,
        )
        output = context_output(
            context,
            mode=body.output_mode,
            limit=body.max_output_tokens or body.token_budget,
        )
        if context.get("context_run_id"):
            run = await session.get(ContextRun, uuid.UUID(context["context_run_id"]))
            if run is not None:
                run.trace = {
                    **run.trace,
                    "runtime": context.get("runtime", {}),
                    **{
                        key: context["retrieval_trace"][key]
                        for key in ("project_resolution", "requested_route", "knowledge_lookup")
                        if key in context.get("retrieval_trace", {})
                    },
                    "output_usage": output["output_usage"],
                    "omitted_counts": output.get("omitted_counts", {}),
                    "compiled_content_tokens": content_tokens(context),
                    "delivered_content_tokens": output.get("delivered_content_tokens", 0),
                    "memory_index_tokens": output.get("memory_index_tokens", 0),
                    "referenced_memory_ids": [
                        item["id"] for item in output.get("memory_index", [])
                    ],
                    "compiled_knowledge_refs": [
                        {key: item[key] for key in ("source", "id", "revision") if key in item}
                        for item in context.get("knowledge_refs", [])
                    ],
                    "delivered_knowledge_refs": [
                        {key: item[key] for key in ("source", "id", "revision") if key in item}
                        for item in output.get("knowledge_refs", [])
                    ],
                    "knowledge_refs_tokens": output.get("knowledge_refs_tokens", 0),
                }
                if body.output_mode == "compact":
                    run.trace = {**run.trace, "compiled_selected": run.selected}
                    run.selected = {
                        key: [item["id"] for item in output.get(key, [])] for key in run.selected
                    }
                if output.get("error"):
                    run.status = "failed"
                    run.error_code = "OUTPUT_BUDGET_TOO_SMALL"
        return output
    except Exception as exc:
        await session.rollback()
        await _record_failed_context(
            body,
            user_id,
            request_id,
            route,
            exc,
            audit["project_id"],
        )
        return _runtime_error_response(exc, request_id)


@router.get("/runs/{run_id}")
async def context_run_diagnostics(
    run_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user_id: str = Depends(verify_token),
) -> dict[str, Any]:
    run = await session.scalar(select(ContextRun).where(
        ContextRun.id == run_id, ContextRun.user_id == user_id,
    ))
    if run is None:
        raise HTTPException(status_code=404, detail="Context run not found")
    return {"context_run_id": str(run.id), "status": run.status,
            "selected": run.selected, "trace": run.trace}


@router.get("/runtime/health")
async def runtime_health(
    session: AsyncSession = Depends(get_session),
    user_id: str = Depends(verify_token),
) -> dict[str, Any]:
    """Check authenticated Hub, database, migration, and embedding dependencies."""
    del user_id
    database = "ok"
    migration_revision = None
    try:
        await session.execute(text("SELECT 1"))
        migration_revision = await session.scalar(text("SELECT version_num FROM alembic_version"))
    except Exception:
        await session.rollback()
        database = "unavailable"
    embedding = "unavailable"
    try:
        async with httpx.AsyncClient(timeout=3) as client:
            response = await client.get(f"{settings.embedding_url}/health")
            embedding = "ok" if response.is_success else "degraded"
    except httpx.HTTPError:
        pass
    return {
        "status": "ok" if database == "ok" else "degraded",
        "hub_version": settings.app_version,
        "schema_version": migration_revision,
        "feature_flags": {
            "context_compiler": settings.context_compiler_enabled,
            "context_policy_shadow": True,
            "context_policy_enforce": settings.context_policy_enforce_enabled,
            "project_automation": settings.project_automation_enabled,
            "unified_context": True,
        },
        "components": {
            "token": "ok",
            "hub": "ok",
            "database": database,
            "embedding": embedding,
        },
    }
