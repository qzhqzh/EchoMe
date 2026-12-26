"""Derived indices only. Rebuilding does not mutate provenance, grants or notices."""

import math
import re
import unicodedata
from collections.abc import Iterator
from typing import Any

import httpx
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import undefer

from app.core.config import settings
from app.models.archive import ArchivePassage as Passage
from app.models.archive import ArchiveVersion as Version
from app.schemas.archive import TIMELINE_LITERAL_LIMIT, Cursor, Entry, Record, checksum
from app.services.content_safety import find_sensitive_content
from app.services.discovery_query import discovery_query_text

WIDTH = 420
OVERLAP = TIMELINE_LITERAL_LIMIT
_HAN = re.compile(r"[\u3400-\u9fff\U00020000-\U0002fa1f]+")
_WORD = re.compile(r"[\w+#]+(?:[.:-][\w+#]+)*", re.UNICODE)
# Directory names can include Han characters. Keep an ASCII basename separate
# from the following Chinese prose (e.g. /资料/a1已经核对).
_PATH = re.compile(
    r"(?<![a-z0-9_.-])(?:[a-z]:)?(?:[/\\][\w+.~-]+(?=[/\\]))*"
    r"[/\\](?:[a-z0-9_+.~-]+|[\w+.~-]+)",
    re.I,
)
_LOCAL = re.compile(r"https?://(?:127\.0\.0\.1|\[::1\])(?::[0-9]{1,5})?/?")


def sensitive(value: str) -> bool:
    return bool(find_sensitive_content(value))


def normalize(value: str) -> str:
    return unicodedata.normalize("NFKC", value).casefold()


def paths(value: str) -> set[str]:
    # POSIX names are case sensitive. Normalize Windows drive paths separately.
    return {path if path.startswith("/") else path.casefold() for path in _PATH.findall(value)}


def han_pairs(value: str) -> set[str]:
    return {g[i : i + 2] for g in _HAN.findall(value) for i in range(len(g) - 1)}


def terms(value: str) -> set[str]:
    """No query-sized truncation when indexing long Chinese documents."""
    folded = normalize(value)
    result = paths(value)
    result.update(_WORD.findall(_HAN.sub(" ", folded)))
    result.update(han_pairs(folded))
    return {t for t in result if 1 < len(t) <= 256}


def query_terms(value: str) -> tuple[set[str], set[str]]:
    topics = terms(discovery_query_text(value)) or terms(value)
    # A model cannot safely disambiguate two machine ids differing by one digit.
    other = terms(_PATH.sub(" ", value))
    codes = {
        t
        for t in other
        if t.isascii() and any(c.isalpha() for c in t) and any(c.isdigit() for c in t)
    }
    ids = paths(value) | codes
    if not ids:
        ids = {
            t
            for t in other
            if t.isascii()
            and t.isdigit()
            and len(t) >= 4
            and not (len(t) == 4 and 1900 <= int(t) <= 2199 and t + "年" in value)
        }
    return topics | ids, ids


def matches_trigger(task: str, trigger: str) -> bool:
    marker = normalize(trigger).strip()
    if not marker:
        return False
    required_paths = paths(trigger)
    if required_paths and not required_paths <= paths(task):
        return False
    if marker.isascii():
        return bool(
            re.search(
                r"(?<![a-z0-9_./-])" + re.escape(marker) + r"(?![a-z0-9_./-])",
                normalize(task),
            )
        )
    return marker in normalize(task)


async def vectors(texts: list[str]) -> list[list[float]] | None:
    """Never send private text through ambient proxies or to a remote embedding URL."""
    host = settings.embedding_url
    if not settings.archive_embeddings_enabled or not _LOCAL.fullmatch(host):
        return None
    if not texts or any(sensitive(text) for text in texts):
        return None
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=3) as client:
            response = await client.post(host.rstrip("/") + "/embed", json={"texts": texts})
            response.raise_for_status()
            data = response.json()["embeddings"]
            if not isinstance(data, list) or len(data) != len(texts):
                return None
            result = []
            for raw in data:
                if not isinstance(raw, list) or len(raw) != 1024:
                    return None
                vector = [float(x) for x in raw]
                if any(not math.isfinite(x) or abs(x) > 1e6 for x in vector) or not any(vector):
                    return None
                result.append(vector)
            return result
    except (httpx.HTTPError, KeyError, TypeError, ValueError, OverflowError):
        return None


def entry_list(record: Record) -> list[Entry]:
    if record.entries:
        return record.entries
    return [Entry(id="summary", at=record.occurred_at, role="derived", text=record.summary or "")]


def windows(text: str) -> Iterator[tuple[int, str]]:
    step = WIDTH - OVERLAP
    offsets = set(range(0, max(1, len(text) - OVERLAP), step))
    # A long identifier can span the overlap. Give it an intact window too.
    for match in re.finditer(r"[A-Za-z0-9_+.#:/~\\-]{81,256}", text):
        if match.start() % step + len(match[0]) > WIDTH:
            offsets.add(match.start())
    for match in _PATH.finditer(text):
        if OVERLAP < len(match[0]) <= 256 and match.start() % step + len(match[0]) > WIDTH:
            offsets.add(match.start())
    for offset in sorted(offsets):
        yield offset, text[offset : offset + WIDTH]


def window_terms(text: str, offset: int, content: str) -> set[str]:
    indexed = terms(content)
    if len(content) == len(text):
        return indexed
    # A cut through QZ-0070 must never manufacture an exact QZ-007 hit.
    return indexed & terms(text[max(0, offset - 257) : offset + len(content) + 257])


def serialize_terms(tokens: set[str], separator: str = " ") -> str:
    """Quote literal lexemes for PostgreSQL's tsvector and tsquery input formats.

    Always bind the resulting text as a value. Never interpolate it into SQL.
    """
    return separator.join(
        "'" + term.replace("\\", "\\\\").replace("'", "''") + "'" for term in sorted(tokens)
    )


async def index_record(
    db: AsyncSession,
    version: Version,
    record: Record,
    *,
    embed: bool = True,
) -> dict[str, int]:
    pieces: list[tuple[Passage, str]] = []
    for number, entry in enumerate(entry_list(record)):
        for offset, content in windows(entry.text):
            passage = Passage(
                owner=version.owner,
                key=version.key,
                revision=version.revision,
                entry=number,
                offset=offset,
                role=entry.role,
                author=entry.author,
                at=entry.at,
                lexemes=serialize_terms(window_terms(entry.text, offset, content)),
                embedding=None,
            )
            pieces.append((passage, content))
    indexed = 0
    if embed and settings.archive_embeddings_enabled:
        for i in range(0, len(pieces), 16):
            batch = pieces[i : i + 16]
            output = await vectors([content for _, content in batch])
            if output is None:
                # Do not make one unavailable service impose a timeout per passage.
                break
            for (part, _), vector in zip(batch, output, strict=True):
                part.embedding = vector
                indexed += 1
    db.add_all(part for part, _ in pieces)
    return {"passages": len(pieces), "vectors": indexed}


async def last_position(db: AsyncSession, owner: str) -> int:
    return int(
        await db.scalar(select(func.max(Version.position)).where(Version.owner == owner)) or 0
    )


async def next_version(
    db: AsyncSession,
    owner: str,
    cursor: Cursor,
) -> tuple[Version | None, int]:
    end = await last_position(db, owner) if cursor.through is None else cursor.through
    version = await db.scalar(
        select(Version)
        .options(undefer(Version.payload))
        .where(
            Version.owner == owner, Version.position == cursor.after + 1, Version.position <= end
        )
    )
    if version is None and cursor.after < end:
        raise ValueError("incomplete snapshot")
    return version, end


async def reindex(db: AsyncSession, owner: str, cursor: Cursor) -> dict[str, Any]:
    version, end = await next_version(db, owner, cursor)
    if version is None:
        return {"through": end, "next": None}
    if checksum(version.payload) != version.digest:
        raise ValueError("corrupt archive")
    await db.execute(
        delete(Passage).where(
            Passage.owner == owner, Passage.key == version.key, Passage.revision == version.revision
        )
    )
    counts = await index_record(db, version, Record.model_validate(version.payload))
    return {
        **counts,
        "through": end,
        "next": version.position if version.position < end else None,
    }
