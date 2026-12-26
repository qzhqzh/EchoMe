"""Private client, evidence adapter and offline transfer contracts."""

import base64
import hashlib
import json
import secrets
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from echome.core.archive import ArchiveError, ArchiveProfile
from echome.core.archive_directory import repack, unpack
from echome.core.archive_sources import codex, prepare
from echome.core.archive_transfer import (
    canonical,
    digest,
    export_archive,
    restore_archive,
    verify_export,
)
from echome.main import app

AT = "2021-03-31T08:30:00-03:00"


def write_profile(path: Path, role: str = "reader", port: int = 18336) -> Path:
    path.write_text(
        json.dumps(
            {
                "role": role,
                "token": "eca_" + secrets.token_urlsafe(32),
                "url": f"http://127.0.0.1:{port}",
                "member_hints": role == "member",
            }
        )
    )
    path.chmod(0o600)
    return path


def test_profiles_require_private_regular_files_and_loopback(tmp_path: Path) -> None:
    file = write_profile(tmp_path / "profile")
    profile = ArchiveProfile.load(file)
    assert profile.role == "reader" and profile.token not in repr(profile)
    link = tmp_path / "link"
    link.symlink_to(file)
    with pytest.raises(ArchiveError):
        ArchiveProfile.load(link)
    file.chmod(0o644)
    with pytest.raises(ArchiveError):
        ArchiveProfile.load(file)
    file.chmod(0o600)
    for value in [
        "http://remote.example:18336",
        "http://127.0.0.1@elsewhere:18336",
        "http://127.0.0.1:18336/?abc",
    ]:
        file.write_text(profile.model_copy(update={"url": value}).model_dump_json())
        with pytest.raises(ArchiveError) as error:
            ArchiveProfile.load(file)
        assert profile.token not in str(error.value)


def test_adapter_deduplicates_mirrors_but_preserves_repeated_words_and_turns(
    tmp_path: Path,
) -> None:
    path = tmp_path / "selected.jsonl"
    lines: list[str] = []

    def add(kind: str, **payload: Any) -> None:
        lines.append(json.dumps({"timestamp": AT, "type": kind, "payload": payload}))

    def msg(key: str, text: str, role: str = "user") -> None:
        block = "input_text" if role == "user" else "output_text"
        add(
            "response_item",
            type="message",
            role=role,
            id=key,
            content=[{"type": block, "text": text}],
        )

    add("session_meta", id="stable-session")
    add("turn_context", turn_id="t1", model="alpha")
    msg("no", "<environment_context>work area")
    msg("no2", "# AGENTS.md instructions for repo")
    msg("no3", "private-system", "developer")
    add("response_item", type="reasoning", encrypted_content="private-reasoning")
    add("event_msg", type="user_message", message="重复")
    add("response_item", type="function_call_output", output="private-tool")
    msg("u1", "重复")
    msg("u2", "重复")
    msg("a1", "建议", "assistant")
    add("event_msg", type="agent_message", message="建议")
    add("turn_context", turn_id="t2", model="beta")
    msg("u3", "重复")
    add("event_msg", type="user_message", message="重复")
    msg("id with spaces", "补充")
    msg("a2", "没有确认", "assistant")
    add(
        "response_item",
        type="message",
        role="user",
        content=[{"type": "input_image", "data": "private-image"}],
    )
    path.write_text("\n".join(lines))
    origin, entries, stats = codex(path, author="Author")
    assert origin["native_id"] == "stable-session"
    assert [e["text"] for e in entries] == ["重复", "重复", "建议", "重复", "补充", "没有确认"]
    assert [e["id"] for e in entries[:4]] == ["u1", "u2", "a1", "u3"]
    assert entries[2]["model"] == "alpha" and entries[-1]["model"] == "beta"
    assert "id with spaces" in entries[4]["anchor"]
    assert stats["paired_mirrors"] == 3 and stats["unrepresented_blocks"] == 1
    assert "private-" not in json.dumps(entries)
    batch, scoped = prepare(path, kind="codex", title="范围", only_turn="t2")
    assert scoped["selected_entries"] == 3
    assert {e["turn"] for e in batch["records"][0]["entries"]} == {"t2"}
    assert (
        batch["records"][0]["key"]
        != prepare(path, kind="codex", title="全部")[0]["records"][0]["key"]
    )
    path.write_text(path.read_text() + "\n{malformed")
    with pytest.raises(ArchiveError, match="invalid_transcript_line_"):
        codex(path)


def test_cli_local_preparation_keeps_original_bytes_and_never_overwrites(tmp_path: Path) -> None:
    markdown = tmp_path / "work.md"
    markdown.write_bytes("日志\r\n原话\r\n".encode())
    out = tmp_path / "prepared.json"
    args = [
        "archive",
        "prepare",
        str(markdown),
        str(out),
        "--title",
        "日记",
        "--kind",
        "journal",
        "--native-id",
        "stable-1",
        "--at",
        AT,
        "--original",
        str(markdown),
        "--topic",
        "资料",
    ]
    runner = CliRunner()
    result = runner.invoke(app, args)
    assert result.exit_code == 0 and "原话" not in result.output
    raw = out.read_bytes()
    assert out.stat().st_mode & 0o077 == 0
    obj = json.loads(raw)
    assert obj["records"][0]["entries"][0]["text"].encode() == markdown.read_bytes()
    assert obj["records"][0]["entries"][0]["role"] == "unknown"
    assert base64.b64decode(obj["blobs"][0]["content_b64"]) == markdown.read_bytes()
    assert runner.invoke(app, args).exit_code != 0 and out.read_bytes() == raw
    with pytest.raises(ArchiveError):
        prepare(markdown, kind="document", title="源", native_id="a", at="2021-03-31")


@pytest.mark.asyncio
async def test_export_directory_verifies_versions_and_roundtrips_without_a_hub(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = b"binary\x00\xff"
    file = tmp_path / "file.bin"
    file.write_bytes(raw)
    note = tmp_path / "text.md"
    note.write_text("原文\n")
    values, _ = prepare(
        note,
        kind="document",
        title="复核",
        native_id="native",
        at=AT,
        original=file,
        labels={"people": ["青禾"], "devices": ["盘"], "projects": [], "topics": ["迁移"]},
    )
    snapshot = {
        "position": 1,
        "revision": 1,
        "batch": "0" * 64,
        "recorded_at": AT,
        "record": values["records"][0],
        "digest": digest(canonical(values["records"][0])),
        "blobs": values["blobs"],
    }
    row = {"snapshot": snapshot, "seal": digest(canonical(snapshot))}
    calls = []

    async def fake_post(
        self: ArchiveProfile, op: str, body: dict[str, Any], **kwargs: Any
    ) -> dict[str, Any]:
        calls.append(op)
        return {"through": 1, **row}

    monkeypatch.setattr(ArchiveProfile, "post", fake_post)
    owner = ArchiveProfile.load(write_profile(tmp_path / "grant", role="owner"))
    a, b = tmp_path / "out.jsonl", tmp_path / "restored.jsonl"
    info = await export_archive(owner, a)
    assert info["versions"] == 1
    with a.open("rb") as stream:
        assert verify_export(stream, info["sha256"]) == [row["seal"]]
    root = tmp_path / "preserved"
    assert unpack(a, root, info["sha256"])["records"] == 1
    assert (root / "attachments" / (digest(raw) + ".bin")).read_bytes() == raw
    key = snapshot["record"]["key"]
    assert json.loads((root / "views" / "unassigned.json").read_text()) == [key]
    assert json.loads((root / "views" / "history.json").read_text()) == {
        key: {"1": "versions/000000000001.json"}
    }
    assert "青禾" in (root / "views" / "people.json").read_text()
    repack(root, b, info["sha256"])
    assert b.read_bytes() == a.read_bytes()
    # A derived view is disposable, an altered original is not.
    (root / "views" / "people.json").write_text("{}")
    repack(root, tmp_path / "from-primary.jsonl", info["sha256"])
    next((root / "texts").glob("*.txt")).write_text("篡改")
    with pytest.raises(ArchiveError):
        repack(root, tmp_path / "invalid.jsonl", info["sha256"])
    assert not (tmp_path / "invalid.jsonl").exists()
    assert owner.token not in a.read_text()
    a.write_bytes(a.read_bytes().replace("原文".encode(), "篡改".encode()))
    with pytest.raises(ArchiveError):
        await restore_archive(owner, a, info["sha256"])
    assert calls == ["export"]


def test_unscoped_repetitions_conflicting_ids_and_only_native_id(tmp_path: Path) -> None:
    path = tmp_path / "ambiguous.jsonl"
    rows: list[dict[str, Any]] = []

    def message(kind: str, text: str, mid: str, stamp: str = AT) -> None:
        item: dict[str, Any] = (
            {"type": "user_message", "message": text}
            if kind == "event_msg"
            else {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": text}],
            }
        )
        if mid:
            item["id"] = mid
        rows.append({"timestamp": stamp, "type": kind, "payload": item})

    rows.append({"type": "session_meta", "payload": {"id": "native"}})
    message("event_msg", "跨年重复", "")
    message("response_item", "跨年重复", "", "2023-03-31T08:30:00-03:00")
    rows.append({"type": "turn_context", "payload": {"turn_id": "t1"}})
    message("event_msg", "有冲突", "p1")
    message("response_item", "有冲突", "p2")
    message("event_msg", "同一条", "stable")
    message("response_item", "同一条", "")
    path.write_text("\n".join(json.dumps(item) for item in rows))
    _, entries, counts = codex(path)
    assert [e["id"] for e in entries] == ["line-2", "line-3", "p1", "p2", "stable"]
    assert entries[-1]["anchor"] == "line:7"
    assert counts["paired_mirrors"] == 1
