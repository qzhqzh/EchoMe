"""Unified MCP context routing, structured errors, and read-only cache fallback."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import stat
import subprocess
import uuid
from contextlib import suppress
from copy import deepcopy
from pathlib import Path
from time import time
from typing import Any

import httpx
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from echome_mcp import __version__
from echome_mcp.hub_client import MCPHubClient
from echome_mcp.profiles import current_profile
from echome_mcp.tools.archive import member_hints

ERROR_SCHEMA_VERSION = "echome.error.v1"
CONTEXT_SCHEMA_VERSION = "echome.context.v1"
CACHE_SCHEMA_VERSION = 2
DEFAULT_CACHE_MAX_AGE_SECONDS = 7 * 24 * 60 * 60


def _cache_directory() -> Path:
    configured = os.getenv("ECHOME_CONTEXT_CACHE_DIR")
    return (
        Path(configured).expanduser()
        if configured
        else Path.home() / ".echome" / "cache" / "context"
    )


def _cache_encryption_key() -> bytes | None:
    """Load or create a local random key without deriving it from Hub credentials."""
    directory = _cache_directory()
    key_path = directory / ".key"
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory_stat = directory.lstat()
        if not stat.S_ISDIR(directory_stat.st_mode) or directory.is_symlink():
            return None
        directory.chmod(0o700)
        try:
            key_stat = key_path.lstat()
            if not stat.S_ISREG(key_stat.st_mode) or key_path.is_symlink():
                return None
            key_path.chmod(0o600)
            key = key_path.read_bytes()
        except FileNotFoundError:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            descriptor = os.open(key_path, flags, 0o600)
            try:
                key = os.urandom(32)
                os.write(descriptor, key)
                os.fchmod(descriptor, 0o600)
            finally:
                os.close(descriptor)
        return key if len(key) == 32 else None
    except OSError:
        return None


def _cache_key(payload: dict[str, Any], namespace: str) -> str:
    stable = {
        key: value
        for key, value in payload.items()
        if key not in {"request_id", "client", "client_version"}
    }
    encoded = json.dumps(
        {
            "namespace": namespace,
            "context_schema_version": CONTEXT_SCHEMA_VERSION,
            "request": stable,
        },
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


def _cache_max_age_seconds() -> int:
    with suppress(ValueError):
        return max(0, int(os.getenv("ECHOME_CONTEXT_CACHE_MAX_AGE_SECONDS", "")))
    return DEFAULT_CACHE_MAX_AGE_SECONDS


def _write_cache(
    payload: dict[str, Any],
    context: dict[str, Any],
    namespace: str,
    encryption_key: bytes | None,
) -> None:
    if encryption_key is None:
        return
    directory = _cache_directory()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    cache_id = _cache_key(payload, namespace)
    path = directory / f"{cache_id}.json"
    temporary = path.with_suffix(".tmp")
    created_at = int(time())
    plaintext = json.dumps(
        {"created_at": created_at, "context": context}, ensure_ascii=False
    ).encode()
    nonce = os.urandom(12)
    ciphertext = AESGCM(encryption_key).encrypt(
        nonce,
        plaintext,
        f"{CONTEXT_SCHEMA_VERSION}\0{cache_id}".encode(),
    )
    temporary.write_text(
        json.dumps(
            {
                "schema_version": CACHE_SCHEMA_VERSION,
                "nonce": base64.b64encode(nonce).decode(),
                "ciphertext": base64.b64encode(ciphertext).decode(),
            }
        ),
        encoding="utf-8",
    )
    temporary.chmod(0o600)
    temporary.replace(path)


def _read_cache(
    payload: dict[str, Any],
    namespace: str,
    encryption_key: bytes | None,
) -> dict[str, Any] | None:
    if encryption_key is None:
        return None
    cache_id = _cache_key(payload, namespace)
    path = _cache_directory() / f"{cache_id}.json"
    try:
        cached = json.loads(path.read_text(encoding="utf-8"))
        if cached.get("schema_version") != CACHE_SCHEMA_VERSION:
            return None
        plaintext = AESGCM(encryption_key).decrypt(
            base64.b64decode(cached["nonce"]),
            base64.b64decode(cached["ciphertext"]),
            f"{CONTEXT_SCHEMA_VERSION}\0{cache_id}".encode(),
        )
        decrypted = json.loads(plaintext)
        created_at = int(decrypted["created_at"])
        age = int(time()) - created_at
        if age < 0 or age > _cache_max_age_seconds():
            return None
        context = decrypted["context"]
    except (OSError, ValueError, KeyError, json.JSONDecodeError, InvalidTag):
        return None
    return context if isinstance(context, dict) else None


def error_contract(exc: Exception, request_id: str | None = None) -> dict[str, Any]:
    """Classify runtime failures without relying on possibly empty exception text."""
    code = "INTERNAL_ERROR"
    message = str(exc).strip() or exc.__class__.__name__
    retryable = False
    degraded = False
    action = "Inspect the EchoMe runtime logs."
    if isinstance(exc, httpx.TimeoutException):
        code = "HUB_TIMEOUT"
        message = "EchoMe Hub request timed out"
        retryable = degraded = True
        action = "Retry or use cached read-only context."
    elif isinstance(exc, httpx.NetworkError):
        code = "HUB_UNAVAILABLE"
        message = "EchoMe Hub is unreachable"
        retryable = degraded = True
        action = "Use cached read-only context or run echome_runtime_health."
    elif isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        code = {
            401: "AUTH_FAILED",
            403: "AUTH_FORBIDDEN",
            404: "NOT_FOUND",
            409: "CONFLICT",
            422: "INVALID_REQUEST",
            429: "RATE_LIMITED",
        }.get(status, "HUB_ERROR")
        retryable = status == 429 or status >= 500
        degraded = status >= 500
        try:
            response_payload = exc.response.json()
            detail = response_payload.get("detail")
            response_error = response_payload.get("error")
            if isinstance(response_error, dict):
                if response_error.get("code"):
                    code = str(response_error["code"])
                if response_error.get("suggested_action"):
                    action = str(response_error["suggested_action"])
                if not detail:
                    detail = response_error.get("message")
            if isinstance(detail, dict) and detail.get("code"):
                code = str(detail["code"])
            if detail:
                message = (
                    detail if isinstance(detail, str) else json.dumps(detail, ensure_ascii=False)
                )
        except (ValueError, AttributeError):
            pass
        if action == "Inspect the EchoMe runtime logs.":
            action = (
                "Check the request and EchoMe authentication." if status < 500 else "Retry later."
            )
    return {
        "schema_version": ERROR_SCHEMA_VERSION,
        "error": {
            "code": code,
            "message": message,
            "retryable": retryable,
            "request_id": request_id or str(uuid.uuid4()),
            "degraded": degraded,
            "suggested_action": action,
        },
    }


async def _local_project_hints(directory: Path | None = None) -> list[str]:
    """Read all available Git identity signals without mutating the repository."""
    commands = [
        ("config", "--get", "remote.origin.url"),
        ("rev-parse", "--show-toplevel"),
    ]
    hints: list[str] = []
    for arguments in commands:
        try:
            process = subprocess.run(
                ["git", *arguments],
                cwd=directory,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=2,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        value = process.stdout.decode().strip()
        if process.returncode == 0 and value and value not in hints:
            hints.append(value)
    return hints


async def _local_project_hint() -> str | None:
    """Backward-compatible primary local project hint."""
    hints = await _local_project_hints()
    return hints[0] if hints else None


def _precise_knowledge_reads(context: dict[str, Any]) -> None:
    """Adapt old Hub discovery hints to exact, complete MCP expansions."""
    refs = context.get("knowledge_refs")
    if not isinstance(refs, list):
        return
    for ref in refs:
        if not isinstance(ref, dict):
            continue
        read = ref.get("read")
        if not isinstance(read, dict) or not isinstance(read.get("arguments"), dict):
            continue
        arguments = read["arguments"]
        if arguments.get("action") != "get":
            continue
        if read.get("tool") == "echome_knowledge_read":
            arguments["view"] = "full"
        elif (
            read.get("tool") == "echome_scene_read"
            and ref.get("kind") == "scene_entry"
            and ref.get("id")
        ):
            arguments["entry_id"] = ref["id"]
            arguments["view"] = "compact"


async def echome_context(
    task: str,
    project_hint: str | None = None,
    project_hints: list[str] | None = None,
    changed_paths: list[str] | None = None,
    mode: str = "auto",
    token_budget: int = 6000,
    limit: int = 20,
    as_of: str | None = None,
    valid_at: str | None = None,
    policy_mode: str = "shadow",
    client: str | None = None,
    client_version: str | None = None,
    output_mode: str = "full",
    max_output_tokens: int | None = None,
    record_run: bool = True,
) -> str:
    """Call the unified Hub route and degrade only to an exact last-known-good read."""
    request_id = str(uuid.uuid4())
    inferred_hints = list(
        dict.fromkeys(
            hint.strip()
            for hint in ([project_hint] if project_hint else []) + (project_hints or [])
            if hint.strip()
        )
    )
    if mode != "personal":
        if not inferred_hints:
            inferred_hints = await _local_project_hints()
        else:
            # An explicit absolute path is the caller's evidence. Never combine an
            # unrelated MCP host cwd with a canonical ID, remote, or foreign path.
            directories = []
            for hint in inferred_hints:
                path = Path(hint).expanduser()
                if path.is_absolute() and path.is_dir() and path not in directories:
                    directories.append(path)
            for directory in directories[:2]:
                inferred_hints.extend(await _local_project_hints(directory))
            inferred_hints = list(dict.fromkeys(inferred_hints))[:11]
    inferred_hint = inferred_hints[0] if inferred_hints else None
    payload: dict[str, Any] = {
        "task": task,
        "project_hint": inferred_hint,
        "project_hints": inferred_hints[1:],
        "changed_paths": changed_paths or [],
        "mode": mode,
        "token_budget": token_budget,
        "limit": limit,
        "as_of": as_of,
        "valid_at": valid_at,
        "policy_mode": policy_mode,
        "record_run": record_run,
        "request_id": request_id,
        "client": client or "mcp",
        "client_version": client_version or __version__,
    }
    if output_mode != "full" or max_output_tokens is not None:
        payload.update(output_mode=output_mode, max_output_tokens=max_output_tokens)
    from echome_mcp.context_output import serialize_context

    def serialize(value: dict[str, Any]) -> str:
        enriched = deepcopy(value) if output_mode == "compact" else value
        _precise_knowledge_reads(enriched)
        compact = output_mode == "compact"
        output = serialize_context(
            enriched, compact=compact, limit=max_output_tokens or token_budget
        )
        if compact and json.loads(output).get("error", {}).get("code") == "OUTPUT_BUDGET_TOO_SMALL":
            # Exact read hints are optional navigation metadata. Never displace
            # useful Hub content or exceed the caller's cap merely to add them.
            return serialize_context(value, compact=True, limit=max_output_tokens or token_budget)
        return output

    client_instance = MCPHubClient()
    cache_namespace = client_instance.cache_namespace
    cache_encryption_key = _cache_encryption_key() if client_instance.cache_enabled else None
    try:
        context = await client_instance.unified_context(payload)
    except Exception as exc:
        failure = error_contract(exc, request_id)
        cached = (
            _read_cache(payload, cache_namespace, cache_encryption_key)
            if failure["error"]["degraded"]
            else None
        )
        if cached is not None:
            cached.pop("archive_notices", None)
            runtime = cached.setdefault("runtime", {})
            runtime.update(
                {
                    "request_id": request_id,
                    "degraded": True,
                    "fallback": "last_known_good",
                }
            )
            cached["degradation_error"] = failure["error"]
            cached["completion_contract"] = {
                "schema_version": "echome.context-completion.v1",
                "report_outcome": False,
                "required_at_task_end": False,
                "outcome_available": False,
                "reason": "Cached context is read-only and does not represent a new context run.",
            }
            return serialize(cached)
        return serialize(failure)
    context.pop("archive_notices", None)
    runtime = context.get("runtime") if isinstance(context, dict) else None
    resolution_required = (
        bool(runtime.get("resolution_required")) if isinstance(runtime, dict) else False
    )
    if not resolution_required:
        with suppress(OSError, TypeError):
            _write_cache(payload, context, cache_namespace, cache_encryption_key)
        if not (as_of or valid_at or context.get("error") or (runtime or {}).get("degraded")):
            hints = await member_hints(task)
            if hints:
                # Add only to this response, after the normal cache has been written.
                output = serialize({**context, "archive_notices": hints})
                if output_mode != "compact" or not json.loads(output).get("error"):
                    return output
    return serialize(context)


async def echome_runtime_health(
    include_policy_readiness: bool = False,
    project_id: str | None = None,
    window_days: int = 30,
) -> str:
    """Report MCP/cache configuration and authenticated Hub component health."""
    request_id = str(uuid.uuid4())
    client = MCPHubClient()
    try:
        hub = await client.runtime_health()
    except Exception as exc:
        return json.dumps(error_contract(exc, request_id), ensure_ascii=False, indent=2)
    payload = {
        **hub,
        "mcp_version": __version__,
        "profile": current_profile(),
        "context_schema_version": CONTEXT_SCHEMA_VERSION,
        "error_schema_version": ERROR_SCHEMA_VERSION,
        "cache": {
            "mode": "read_only_last_known_good",
            "directory": str(_cache_directory()),
            "encryption": "aes-256-gcm-local-random-key",
            "enabled": client.cache_enabled,
            "key_source": "local_random_file",
            "max_age_seconds": _cache_max_age_seconds(),
        },
        "request_id": request_id,
    }
    if include_policy_readiness:
        try:
            payload["context_policy_readiness"] = await client.context_policy_readiness(
                project_id=project_id,
                window_days=window_days,
            )
        except Exception as exc:
            payload["context_policy_readiness"] = {
                "status": "unavailable",
                "eligible_for_canary": False,
                "auto_enforce": False,
                "error": error_contract(exc, request_id)["error"],
            }
    return json.dumps(payload, ensure_ascii=False, indent=2)


async def echome_context_outcome(
    context_run_id: str,
    outcome: str,
    idempotency_key: str,
    policy_effect: str | None = None,
    reported_by: str = "ai",
    source: str = "mcp",
    project_event_id: str | None = None,
    note: str | None = None,
) -> str:
    """Append explicit evidence about whether a delivered context helped."""
    payload = {
        "context_run_id": context_run_id,
        "outcome": outcome,
        "policy_effect": policy_effect,
        "reported_by": reported_by,
        "source": source,
        "project_event_id": project_event_id,
        "note": note,
        "idempotency_key": idempotency_key,
    }
    result = await MCPHubClient().create_context_outcome(payload)
    return json.dumps(result, ensure_ascii=False, indent=2)
