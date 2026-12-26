"""The dedicated stdio extension must not affect normal clients or persisted context."""

import json
import secrets
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from echome.core.archive import PROFILE_ENV, ArchiveError, ArchiveProfile
from echome_mcp import runtime
from echome_mcp.profiles import CORE_TOOL_NAMES
from echome_mcp.server import call_tool, list_tools
from echome_mcp.tools.archive import archive_call, archive_tools, member_hints, stdio_archive
from echome_mcp.tools.browse import echome_search_summary
from echome_mcp.tools.capabilities import capabilities_payload


def profile(path: Path, monkeypatch: pytest.MonkeyPatch, role: str = "member") -> None:
    path.write_text(
        json.dumps(
            {
                "role": role,
                "url": "http://127.0.0.1:19000",
                "member_hints": True,
                "token": "eca_" + secrets.token_urlsafe(32),
            }
        )
    )
    path.chmod(0o600)
    monkeypatch.setenv(PROFILE_ENV, str(path))
    monkeypatch.setenv("ECHOME_MCP_PROFILE", "core")


@pytest.mark.asyncio
async def test_archive_never_bound_by_http_env_and_no_profile_switch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "profile"
    profile(path, monkeypatch, "owner")
    with stdio_archive():
        assert not archive_tools()
    profile(path, monkeypatch, "reader")
    assert {t.name for t in await list_tools()} == CORE_TOOL_NAMES
    result = await call_tool("echome_archive_read", {"action": "get", "key": "secret"})
    assert result.isError
    with stdio_archive():
        available = {t.name for t in await list_tools()}
        assert available == CORE_TOOL_NAMES | {"echome_archive_read"}
        assert set(capabilities_payload()["available_tools"]) == available
        assert await member_hints("test") is None
        with pytest.raises(ArchiveError):
            await archive_call("echome_archive_read", {"action": "export"})
        profile(path, monkeypatch, "member")
        assert not archive_tools()
        assert await member_hints("new task") is None
    assert not archive_tools()
    with stdio_archive():
        assert {t.name for t in archive_tools()} == {"echome_archive_read", "echome_archive_ack"}
        with pytest.raises(ArchiveError):
            await archive_call("echome_archive_read", {"action": "get", "key": "abc"})
        with pytest.raises(ArchiveError):
            await archive_call("echome_archive_ack", {"notice_id": "a", "confirmed": False})


@pytest.mark.asyncio
async def test_live_hints_do_not_survive_fallback_or_displace_primary_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "member"
    profile(path, monkeypatch)
    primary = {
        "schema_version": "echome.context.v1",
        "runtime": {"degraded": False},
        "memories": [{"title": "useful"}],
    }
    client = Mock(cache_namespace="test", cache_enabled=True)
    client.unified_context = AsyncMock(return_value=primary)
    monkeypatch.setattr(runtime, "MCPHubClient", lambda: client)
    monkeypatch.setattr(runtime, "_cache_encryption_key", lambda: b"x" * 32)
    cache = Mock()
    monkeypatch.setattr(runtime, "_write_cache", cache)
    summary = "待核对备份，不含原文" * 28
    fetched = AsyncMock(return_value={"items": [{"summary": summary, "notice_id": "abc"}]})
    monkeypatch.setattr(ArchiveProfile, "post", fetched)
    with stdio_archive():
        ctx = json.loads(await runtime.echome_context("备份", mode="personal"))
        assert ctx["archive_notices"]["items"][0]["summary"] == summary
        assert "archive_notices" not in primary and "archive_notices" not in cache.call_args.args[1]
        assert fetched.call_args.args[0] == "read"
        assert fetched.call_args.args[1] == {
            "action": "inbox",
            "query": "备份",
            "limit": 2,
            "unread": True,
        }
        compact = await runtime.echome_context(
            "备份",
            mode="personal",
            output_mode="compact",
            max_output_tokens=460,
        )
        assert (
            len(compact.encode()) <= 460
            and "archive_notices" not in compact
            and "useful" in compact
        )
        before = fetched.await_count
        assert await member_hints("api_key=synthetic-secret-for-test") is None
        assert await member_hints("核对eca_" + secrets.token_urlsafe(32)) is None
        await runtime.echome_context("备份", mode="personal", as_of="2024-01-01T00:00:00Z")
        assert fetched.await_count == before
        fetched.side_effect = ArchiveError("archive_unavailable")
        assert "archive_notices" not in await runtime.echome_context("备份", mode="personal")
        client.unified_context.side_effect = httpx.ConnectError("offline")
        monkeypatch.setattr(
            runtime,
            "_read_cache",
            lambda *args: {
                "runtime": {},
                "memories": [{"title": "cached"}],
                "archive_notices": {"items": [summary]},
            },
        )
        fallback = json.loads(await runtime.echome_context("备份", mode="personal"))
        assert fallback["runtime"]["degraded"] and "archive_notices" not in fallback
        assert fetched.await_count == before + 1
        path.unlink()
        assert not archive_tools()


@pytest.mark.asyncio
async def test_no_background_archive_request_in_ordinary_context(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    profile(tmp_path / "credential", monkeypatch)
    fake = AsyncMock()
    monkeypatch.setattr(ArchiveProfile, "post", fake)
    hub = Mock(cache_enabled=False, cache_namespace="test")
    hub.unified_context = AsyncMock(return_value={"runtime": {}, "memories": []})
    monkeypatch.setattr(runtime, "MCPHubClient", lambda: hub)
    await runtime.echome_context("some task", mode="personal")
    fake.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("limit", "expected"), [(30, 20), (6, 20), (3, 12)])
async def test_summary_fallback_respects_search_limit_and_active_status(
    limit: int,
    expected: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = AsyncMock()
    client.browse_memories.return_value = {"items": []}
    client.search.return_value = {"results": [{"id": "a", "title": "Archive proposal"}]}
    monkeypatch.setattr("echome_mcp.tools.browse.MCPHubClient", lambda: client)
    out = await echome_search_summary(query="档案", limit=limit)
    assert "Archive proposal" in out
    assert client.search.call_args.kwargs["top_k"] == expected
    for status in ("archived", "ai_review"):
        assert "No memories" in await echome_search_summary(query="档案", status=status)
    client.search.assert_awaited_once()
