"""Explicit single-source adapters. Never scan a workspace or archive tool traces."""

import base64
import hashlib
import json
import re
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

from echome.core.archive import ArchiveError

_KEY = re.compile("[A-Za-z0-9][A-Za-z0-9:._-]{0,159}")
_SCAFFOLD = (
    "# AGENTS.md instructions for ",
    "<environment_context>",
    "<permissions instructions>",
    "<turn_aborted>",
    "<subagent_notification>",
    "<skills_instructions>",
    "<INSTRUCTIONS>",
    "<developer_instructions>",
    "<system_reminder>",
    "<command_sessions>",
)


def identity(value: str, prefix: str) -> str:
    if _KEY.fullmatch(value):
        return value
    return prefix + "-" + hashlib.sha256(value.encode()).hexdigest()


def timestamp(value: Any) -> str:
    if not isinstance(value, str) or datetime.fromisoformat(value).tzinfo is None:
        raise ArchiveError("explicit_time_zone_required")
    return value


def visible_text(kind: str, item: dict[str, Any]) -> tuple[str, str] | None:
    if kind == "event_msg" and item.get("type") in ("user_message", "agent_message"):
        role = "user" if item["type"] == "user_message" else "assistant"
        text = item.get("message")
        if not isinstance(text, str):
            raise ArchiveError("invalid_message")
    elif kind == "response_item" and item.get("type") == "message":
        role = str(item.get("role"))
        if role not in ("user", "assistant"):
            return None
        expected = "input_text" if role == "user" else "output_text"
        blocks = [
            block["text"]
            for block in item.get("content", [])
            if isinstance(block, dict)
            and block.get("type") == expected
            and isinstance(block.get("text"), str)
        ]
        text = "\n".join(blocks)
    else:
        return None
    if not text.strip() or text.lstrip().startswith(_SCAFFOLD):
        return None
    if role == "assistant" and item.get("phase") not in (None, "commentary", "final_answer"):
        return None
    return role, text


def codex(
    path: Path,
    *,
    author: str | None = None,
    only_turn: str | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, int]]:
    """Keep repeated messages. Pair each event/response mirror at most once per turn."""
    rows: list[dict[str, Any]] = []
    counts: Counter[str] = Counter()
    pending: dict[tuple[str, str, str, str], list[tuple[int, str]]] = defaultdict(list)
    native = ""
    model: str | None = None
    turn = ""
    with path.open("rb") as stream:
        for number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            counts["lines"] += 1
            try:
                event = json.loads(line)
                item = event["payload"]
                kind = event["type"]
                if not isinstance(item, dict) or not isinstance(kind, str):
                    raise ValueError
                if kind == "session_meta":
                    session = item["id"]
                    if not isinstance(session, str) or not session or native and native != session:
                        raise ValueError
                    native = session
                    model = item.get("model")
                if kind == "event_msg" and item.get("type") in {"task_complete", "turn_aborted"}:
                    pending.clear()
                    turn = ""
                if (
                    kind == "turn_context"
                    or kind == "event_msg"
                    and item.get("type") == "task_started"
                ):
                    next_turn = str(item.get("turn_id") or "")
                    if turn != next_turn:
                        pending.clear()
                    turn = next_turn
                    model = item.get("model") or model
                if only_turn and turn != only_turn:
                    counts["out_of_scope"] += 1
                    continue
                if (
                    kind == "response_item"
                    and item.get("type") == "message"
                    and item.get("role") in {"user", "assistant"}
                ):
                    counts["unrepresented_blocks"] += sum(
                        not isinstance(part, dict)
                        or part.get("type") not in {"input_text", "output_text"}
                        for part in item.get("content", [])
                    )
                pair = visible_text(kind, item)
                if not pair:
                    counts["excluded"] += 1
                    continue
                role, text = pair
                supplied_id = str(item.get("id") or "")
                native_id = supplied_id or f"line-{number}"
                anchor = f"line:{number}"
                if not _KEY.fullmatch(native_id):
                    anchor += "#native-id:" + native_id
                if not turn:
                    counts["unscoped_messages"] += 1
                entry = {
                    "id": identity(native_id, "msg"),
                    "at": timestamp(event["timestamp"]),
                    "role": role,
                    "author": author if role == "user" else None,
                    "model": model if role == "assistant" else None,
                    "anchor": anchor,
                    "turn": identity(turn, "turn") if turn else None,
                    "text": text,
                }
                opposite = "event_msg" if kind == "response_item" else "response_item"
                matches = pending[(turn, role, text, opposite)]
                # Matching text is not a stable identity. Without a turn, require
                # the same native id. In one turn never merge conflicting ids.
                match = next((m for m in matches if supplied_id and m[1] == supplied_id), None)
                if match is None and turn:
                    match = next((m for m in matches if not supplied_id or not m[1]), None)
                if match is not None:
                    matches.remove(match)
                    index, previous_id = match
                    if (supplied_id and not previous_id) or (
                        kind == "response_item" and bool(supplied_id) == bool(previous_id)
                    ):
                        rows[index] = entry
                    counts["paired_mirrors"] += 1
                else:
                    pending[(turn, role, text, kind)].append((len(rows), supplied_id))
                    rows.append(entry)
            except (ValueError, TypeError, KeyError, AttributeError, ArchiveError):
                raise ArchiveError(f"invalid_transcript_line_{number}") from None
            if len(rows) > 2048:
                raise ArchiveError("select_one_turn_for_large_chat")
    if not native or not rows:
        raise ArchiveError("missing_native_session_or_visible_messages")
    if len({entry["id"] for entry in rows}) != len(rows):
        raise ArchiveError("duplicate_native_message_id")
    origin = {"system": "codex", "native_id": native}
    if only_turn:
        origin["native_id"] += ":turn:" + only_turn
    counts["selected_entries"] = len(rows)
    return origin, rows, dict(counts)


def prepare(
    path: Path,
    *,
    kind: str,
    title: str,
    native_id: str | None = None,
    at: str | None = None,
    author: str | None = None,
    only_turn: str | None = None,
    labels: dict[str, list[str]] | None = None,
    original: Path | None = None,
) -> tuple[dict[str, Any], dict[str, int]]:
    if not path.is_file() or path.is_symlink():
        raise ArchiveError("select_a_regular_file")
    if kind == "codex":
        if at or native_id or original:
            raise ArchiveError("codex_uses_its_own_attribution")
        origin, entries, stats = codex(path, author=author, only_turn=only_turn)
        kind = "chat"
    elif kind in ("journal", "document"):
        if not native_id or not at or only_turn:
            raise ArchiveError("native_id_and_at_required")
        if path.stat().st_size > 2_000_000:
            raise ArchiveError("select_one_shorter_document")
        text = path.read_bytes().decode("utf-8")
        if not text.strip() or len(text) > 500_000 or "\x00" in text:
            raise ArchiveError("invalid_text_document")
        origin = {"system": kind, "native_id": native_id}
        entries = [
            {
                "id": "body",
                "at": timestamp(at),
                "text": text,
                "anchor": "line:1",
                "author": author,
                "role": "author" if author else "unknown",
            }
        ]
        stats = {"selected_entries": 1, "lines": len(text.splitlines())}
    else:
        raise ArchiveError("expected_codex_journal_or_document")
    key = origin["system"] + "-" + hashlib.sha256(origin["native_id"].encode()).hexdigest()
    record: dict[str, Any] = {
        "key": key,
        "kind": kind,
        "title": title,
        "origin": origin,
        "labels": labels or {},
        "occurred_at": entries[0]["at"],
        "entries": entries,
    }
    batch: dict[str, Any] = {"records": [record]}
    if original:
        if (
            original.is_symlink()
            or not original.is_file()
            or not 0 < original.stat().st_size <= 5_000_000
        ):
            raise ArchiveError("invalid_original_file")
        raw = original.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        record["attachments"] = [{"filename": original.name, "digest": digest, "entry": "body"}]
        batch["blobs"] = [{"digest": digest, "content_b64": base64.b64encode(raw).decode("ascii")}]
        stats["attachment_bytes"] = len(raw)
    return batch, stats
