"""Run only against a synthetic archive lab. Uses separate real CLI and MCP processes."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

Json = dict[str, Any]
DATE = "2022-12-25T13:33:29+08:00"
ITEM = "六块海岬硬盘已经退给供货商，资料迁过了。我没说迁往哪里。"
MARKER = "私人票据 ZB-014"
TASK = "准备备份时，QZ-007 有什么需要复核？"


def synthetic_dialogue() -> str:
    def message(role: str, text: str, key: str) -> Json:
        return {
            "type": "message",
            "role": role,
            "id": key,
            "content": [{"type": "input_text" if role == "user" else "output_text", "text": text}],
        }

    entries = [
        ("session_meta", {"id": "mock-chat-1", "model": "model-a"}),
        ("turn_context", {"turn_id": "turn-A"}),
        ("event_msg", {"type": "user_message", "message": ITEM}),
        ("response_item", message("user", ITEM, "u1")),
        ("response_item", {"type": "reasoning", "text": "excluded-not-visible"}),
        ("response_item", message("assistant", "建议公开所有付款凭证。", "a1")),
        ("event_msg", {"type": "agent_message", "message": "建议公开所有付款凭证。"}),
        ("turn_context", {"turn_id": "turn-B", "model": "model-b"}),
        ("response_item", message("user", "没有授权共享。" + MARKER, "u2")),
        ("response_item", message("user", "我想把经历整理成一本志，每件往事都是一个章节。", "u3")),
    ]
    return "".join(
        json.dumps({"timestamp": DATE, "type": kind, "payload": payload}, ensure_ascii=False) + "\n"
        for kind, payload in entries
    )


def environment(root: Path, actor: str) -> dict[str, str]:
    env = {
        "HOME": str(root / "home"),
        "ECHOME_MCP_PROFILE": "core",
        "NO_PROXY": "127.0.0.1",
        "PATH": os.environ["PATH"],
        "PYTHONUTF8": "1",
    }
    if actor:
        env["ECHOME_ARCHIVE_PROFILE"] = str(root / "profiles" / f"{actor}.json")
    return env


def cli(
    root: Path,
    *args: str | Path,
    actor: str = "owner",
    body: Json | None = None,
) -> Json:
    command = str(Path(sys.executable).parent / "echome")
    result = subprocess.run(
        [command, "archive", *args],
        env=environment(root, actor),
        cwd=root,
        timeout=90,
        input=json.dumps(body) if body else "",
        text=True,
        capture_output=True,
        check=False,
    )
    if result.returncode:
        raise RuntimeError(f"CLI {args[0]} failed ({result.returncode})")
    return dict(json.loads(result.stdout))


@asynccontextmanager
async def mcp(root: Path, actor: str) -> AsyncIterator[ClientSession]:
    server = StdioServerParameters(
        command=sys.executable, args=["-m", "echome_mcp"], cwd=root, env=environment(root, actor)
    )
    async with stdio_client(server) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        names = {tool.name for tool in (await session.list_tools()).tools}
        extra = {name for name in names if name.startswith("echome_archive_")}
        expected = (
            {"echome_archive_read"}
            if actor == "reader"
            else (
                {"echome_archive_read", "echome_archive_ack"}
                if actor in {"ops", "other"}
                else set()
            )
        )
        assert extra == expected and len(names) == 20 + len(expected)
        capabilities = await tool(session, "echome_capabilities", {})
        assert set(capabilities["available_tools"]) == names
        yield session


async def tool(session: ClientSession, name: str, body: Json) -> Json:
    result = await session.call_tool(name, body)
    if result.isError or not result.structuredContent:
        raise RuntimeError(f"{name} failed on synthetic input")
    return dict(result.structuredContent)


async def task(session: ClientSession, query: str) -> Json:
    return await tool(
        session,
        "echome_context",
        {
            "task": query,
            "mode": "personal",
            "record_run": False,
            "output_mode": "compact",
            "max_output_tokens": 6000,
        },
    )


def ingest(root: Path, work: Path) -> tuple[str, str]:
    chat = work / "messages.jsonl"
    chat.write_text(synthetic_dialogue())
    log = work / "work.md"
    log.write_text("# 合成迁移记录\nQZ-007 已停用。旧路径不能继续用于备份。尚缺完整性验收材料。\n")
    original = work / "synthetic.bin"
    original.write_bytes(b"\0synthetic example\xff")
    a, b = work / "chat.json", work / "journal.json"
    parsed = cli(
        root,
        "prepare",
        chat,
        a,
        "--kind",
        "codex",
        "--title",
        "退盘讨论",
        "--author",
        "青禾",
        "--device",
        "QZ-007",
        "--topic",
        "退盘",
    )
    assert parsed["selected_entries"] == 4 and parsed["paired_mirrors"] == 2
    assert "excluded-not-visible" not in a.read_text()
    journal = cli(
        root,
        "prepare",
        log,
        b,
        "--kind",
        "journal",
        "--title",
        "迁移记录",
        "--native-id",
        "lab-journal",
        "--at",
        DATE,
        "--author",
        "记录员",
        "--device",
        "QZ-007",
        "--topic",
        "退盘",
        "--original",
        original,
    )
    source = json.loads(a.read_text())["records"][0]
    batch = json.loads(b.read_text())
    event = {
        "key": "synthetic-return",
        "kind": "event",
        "title": "合成退盘事件",
        "occurred_at": DATE,
        "labels": {"devices": ["QZ-007"], "topics": ["退盘"]},
        "status": "reported",
        "summary": "用户报告退回六块海岬盘且迁过资料。",
        "unknowns": ["迁移目的地", "是否校验通过"],
        "evidence": [
            {"key": parsed["key"], "revision": 1, "entry": "u1"},
            {"key": journal["key"], "revision": 1, "entry": "body"},
        ],
    }
    batch["records"].extend([source, event])
    bundle = work / "batch.json"
    bundle.write_text(json.dumps(batch, ensure_ascii=False))
    before = cli(root, "read", body={"action": "status"})
    preview = cli(root, "preview", bundle)
    if before["versions"] and (
        before["versions"] != 3 or any(c["action"] != "unchanged" for c in preview["changes"])
    ):
        raise RuntimeError(
            "Smoke requires an empty lab namespace or the identical synthetic fixture"
        )
    first = cli(root, "apply", bundle, "--plan", preview["plan"])
    assert first["written"]["versions"] == 3 - before["versions"]
    assert cli(root, "apply", bundle, "--plan", preview["plan"])["written"]["versions"] == 0
    request = work / "attachment.json"
    request.write_text(
        json.dumps({"key": journal["key"], "revision": 1, "digest": batch["blobs"][0]["digest"]})
    )
    saved = work / "verified.bin"
    cli(root, "attachment", request, saved)
    assert saved.read_bytes() == original.read_bytes()
    return parsed["key"], journal["key"]


async def run(root: Path, work: Path) -> dict[str, Any]:
    chat, log = ingest(root, work)
    print("PASS single-source preparation, pinned import, idempotence and blob read", flush=True)
    summary = work / "release.json"
    summary.write_text(
        json.dumps(
            {
                "key": "synthetic-return",
                "revision": 1,
                "recipient": "ops",
                "summary": "旧设备已退回。使用备份前核实新位置和校验结果。",
                "triggers": ["QZ-007", "备份"],
                "expires_at": (datetime.now(UTC) + timedelta(hours=12)).isoformat(),
            },
            ensure_ascii=False,
        )
    )
    notice = cli(root, "publish", summary)
    async with mcp(root, "reader") as reader:
        read = "echome_archive_read"
        hits = (
            await tool(reader, read, {"action": "recall", "role": "user", "query": "海岬硬盘"})
        )["data"]
        assert hits["items"][0]["ref"]["key"] == chat
        row = (
            await tool(reader, read, {"action": "get", **hits["items"][0]["ref"], "surrounding": 1})
        )["data"]
        assert row["entry"]["text"] == ITEM and row["entry"]["role"] == "user"
        assert row["surrounding"][0]["role"] == "assistant"
        first = await tool(
            reader,
            read,
            {"action": "timeline", "role": "user", "query": "共享", "order": "oldest", "limit": 1},
        )
        assert first["data"]["items"][0]["ref"]["entry"] == "u2"
        assert "没有授权" in first["data"]["items"][0]["snippet"]
        event = (await tool(reader, read, {"action": "get", "key": row["related"][0]["key"]}))[
            "data"
        ]
        assert event["unknowns"] == ["迁移目的地", "是否校验通过"]
        assert {ref["key"] for ref in event["evidence"]} == {chat, log}
        ordinary = await task(reader, TASK)
        assert "archive_notices" not in ordinary and ITEM not in str(ordinary)
    print(
        "PASS independent reader, first mention, attribution, two sources, unknowns, no auto-read",
        flush=True,
    )
    async with mcp(root, "ops") as ops:
        assert not (await task(ops, "学生餐厅的菜谱")).get("archive_notices")
        overlay = (await task(ops, TASK))["archive_notices"]
        assert overlay["items"][0]["notice_id"] == notice["notice_id"]
        assert MARKER not in str(overlay) and chat not in str(overlay) and log not in str(overlay)
        assert (await ops.call_tool(read, {"action": "get", "key": chat})).isError
    receipts = cli(root, "read", body={"action": "receipts"})
    assert receipts["items"][0]["fetched_at"] and not receipts["items"][0]["acknowledged_at"]
    async with mcp(root, "other") as other:
        assert (await tool(other, read, {"action": "inbox"}))["data"]["items"] == []
        assert "archive_notices" not in await task(other, TASK)
    async with mcp(root, "ops") as ops:
        ref = {"notice_id": notice["notice_id"], "confirmed": True}
        assert (await tool(ops, "echome_archive_ack", ref))["data"]["acknowledged_at"]
        assert "archive_notices" not in await task(ops, TASK)
        cli(root, "revoke", notice["notice_id"])
        result = (await tool(ops, read, {"action": "inbox"}))["data"]
        assert notice["notice_id"] not in str(result)
    async with mcp(root, "") as default:
        assert "archive_notices" not in await task(default, TASK)
    print(
        "PASS two member identities, fresh stdio sessions, task match, ack, revoke and default profile",
        flush=True,
    )
    saved, copy = work / "export.jsonl", work / "copy.jsonl"
    export = cli(root, "export", saved)
    assert cli(root, "verify", saved, "--sha256", export["sha256"])["verified"]
    restored = cli(root, "restore", saved, "--sha256", export["sha256"], actor="restore")
    assert restored["versions"] == 3
    assert cli(root, "reindex", actor="restore")["versions"] == 3
    assert (
        cli(root, "export", copy, actor="restore") == export
        and copy.read_bytes() == saved.read_bytes()
    )
    assert not cli(root, "read", body={"action": "receipts"}, actor="restore")["items"]
    print(
        "PASS portable export, integrity, recovery, reindex and byte-identical export without grants",
        flush=True,
    )
    return {
        "chat": chat,
        "journal": log,
        "event": "synthetic-return",
        "versions": export["versions"],
    }


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("Pass an isolated temporary archive lab directory")
    root = Path(sys.argv[1]).resolve()
    if not (root / "synthetic-only").is_file():
        raise SystemExit("Refusing to run outside a synthetic lab")
    with tempfile.TemporaryDirectory(dir=root) as work:
        print(json.dumps(asyncio.run(run(root, Path(work))), ensure_ascii=False))


if __name__ == "__main__":
    main()
