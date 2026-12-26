"""Scope both candidate lanes before ranking. Fetch text only for the final citations."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Row, Text, and_, cast, func, literal, select, text, tuple_
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, TSQUERY
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.archive import ArchivePassage as Passage
from app.models.archive import ArchiveVersion as Version
from app.schemas.archive import SOURCES, Read, Record
from app.services.archive_index import (
    WIDTH,
    han_pairs,
    normalize,
    query_terms,
    serialize_terms,
    terms,
    vectors,
)
from app.services.archive_read import coverage, validity, view_filters
from app.services.memory_retrieval import DEFAULT_MIN_SOURCE_SCORE, DISCOVERY_SEMANTIC_FLOOR

_JOIN = and_(
    Passage.owner == Version.owner, Passage.key == Version.key, Passage.revision == Version.revision
)
_ENTRY = func.jsonb_extract_path(Version.payload, "entries", cast(Passage.entry, Text), type_=JSONB)
_BODY = func.coalesce(_ENTRY["text"].astext, Version.payload["summary"].astext)
_PART = func.substr(_BODY, Passage.offset + 1, WIDTH)
_POOL = 64


@dataclass(frozen=True)
class Window:
    key: str
    revision: int
    entry: int
    offset: int
    at: datetime
    marker: str = ""
    score: float = 0
    match: str = "timeline"

    @property
    def identity(self) -> tuple[str, int, int, int]:
        return self.key, self.revision, self.entry, self.offset


async def citations(db: AsyncSession, owner: str, windows: list[Window]) -> list[dict[str, Any]]:
    if not windows:
        return []
    # Return one slice, not the entire transcript for every vector candidate.
    query = (
        select(
            Version,
            Passage.entry,
            Passage.offset,
            Passage.role,
            Passage.author,
            _ENTRY.op("-")(cast("text", Text)).label("metadata"),
            _PART.label("part"),
        )
        .select_from(Passage)
        .join(Version, _JOIN)
        .where(
            Version.owner == owner,
            Version.latest,
            tuple_(Passage.key, Passage.revision, Passage.entry, Passage.offset).in_(
                [w.identity for w in windows]
            ),
        )
    )
    found = {
        (v.key, v.revision, num, offset): (v, role, author, metadata or {}, part)
        for v, num, offset, role, author, metadata, part in (await db.execute(query)).all()
    }
    items = []
    for window in windows:
        version, role, author, metadata, part = found[window.identity]
        hit = part.find(window.marker)
        if hit < 0:
            hit = max(0, normalize(part).find(normalize(window.marker)))
        prefix = min(64, max(0, 240 - len(window.marker)))
        start = min(max(hit - prefix, 0), max(len(part) - 240, 0))
        label = "source_only"
        if version.kind not in SOURCES:
            await db.refresh(version, ["payload"])
            label = await validity(db, version, Record.model_validate(version.payload))
        item = {
            "ref": {
                "key": window.key,
                "revision": window.revision,
                "entry": metadata.get("id", "summary"),
                "offset": window.offset + start,
            },
            "kind": version.kind,
            "title": version.title,
            "at": window.at,
            "role": role,
            "author": author,
            "anchor": metadata.get("anchor"),
            "quoted_from": metadata.get("quoted_from"),
            "state_key": version.state_key,
            "snippet": part[start : start + 240],
            "validity": label,
            "match": window.match,
        }
        if window.match not in {"timeline", "literal_substring"}:
            item["score"] = round(window.score, 5)
        items.append(item)
    return items


async def timeline(db: AsyncSession, owner: str, request: Read) -> dict[str, Any]:
    """Message time, including later turns of a conversation begun in a different month."""
    order = Passage.at.asc() if request.order == "oldest" else Passage.at.desc()
    filters = view_filters(owner, request, passages=True)
    fields = (Passage.key, Passage.revision, Passage.entry)
    if request.query:
        # A first mention must be found before pagination, not chosen from a
        # semantic top-k. The overlap guarantees a full window for every literal.
        # Only Han pairs are safe as a prefilter for arbitrary substrings.
        pairs = han_pairs(normalize(request.query))
        if pairs:
            filters.append(
                Passage.lexemes.bool_op("@@")(cast(literal(serialize_terms(pairs, " & ")), TSQUERY))
            )
        filters.append(func.strpos(_PART, request.query) > 0)
        selection = select(*fields, func.min(Passage.offset), Passage.at).group_by(
            *fields, Passage.at
        )
    else:
        filters.append(Passage.offset == 0)
        selection = select(*fields, Passage.offset, Passage.at)
    rows = (
        await db.execute(
            selection.join(Version, _JOIN)
            .where(*filters)
            .order_by(order, Passage.key, Passage.entry)
            .offset(request.offset)
            .limit(request.limit + 1)
        )
    ).all()
    match = "literal_substring" if request.query else "timeline"
    windows = [
        Window(key, rev, entry, offset, at, request.query or "", match=match)
        for key, rev, entry, offset, at in rows[: request.limit]
    ]
    return {
        "coverage": await coverage(db, owner, request),
        "items": await citations(db, owner, windows),
        "next_offset": request.offset + request.limit if len(rows) > request.limit else None,
    }


async def shortlist(
    db: AsyncSession,
    owner: str,
    request: Read,
    tokens: set[str],
    identifiers: set[str],
    vector: list[float] | None,
) -> list[Row[Any]]:
    filters = view_filters(owner, request, passages=True)
    similarity = (1.0 - Passage.embedding.cosine_distance(vector)) if vector else literal(0.0)
    fields = (Passage.key, Passage.revision, Passage.entry, Passage.offset, Passage.at)
    base = select(*fields).join(Version, _JOIN).where(*filters)
    timestamp = Passage.at.asc() if request.order == "oldest" else Passage.at.desc()
    tie = [timestamp, Passage.key, Passage.entry, Passage.offset]
    rows: list[Row[Any]] = []
    indexed = func.tsvector_to_array(Passage.lexemes, type_=ARRAY(Text))
    if tokens:
        # Do not detoast a 1024-d float vector for every lexical match.
        # Only the bounded selection needs a cosine distance. Exact identifiers
        # require no semantic fallback, even when the index contains a close twin.
        any_term = cast(literal(serialize_terms(tokens, " | ")), TSQUERY)
        required = (
            cast(literal(serialize_terms(identifiers, " & ")), TSQUERY) if identifiers else any_term
        )
        selection = base.where(Passage.lexemes.bool_op("@@")(required))
        if len(tokens) > 1 and tokens - identifiers:
            # Many years of updates may name the same device. Pick passages
            # matching the question before applying the candidate limit.
            selection = selection.order_by(func.ts_rank(Passage.lexemes, any_term).desc())
        chosen = selection.order_by(*tie).limit(_POOL).subquery()
        lexical = (
            select(*fields, indexed, similarity.label("similarity"))
            .join(
                chosen,
                and_(
                    Passage.key == chosen.c.key,
                    Passage.revision == chosen.c.revision,
                    Passage.entry == chosen.c.entry,
                    Passage.offset == chosen.c.offset,
                ),
            )
            .where(Passage.owner == owner)
        )
        rows.extend((await db.execute(lexical)).all())
    if vector:
        semantic = (
            base.add_columns(indexed, similarity.label("similarity"))
            .where(Passage.embedding.is_not(None))
            .order_by(similarity.desc(), *tie)
            .limit(_POOL)
        )
        rows.extend((await db.execute(semantic)).all())
    return rows


async def recall(db: AsyncSession, owner: str, request: Read) -> dict[str, Any]:
    query = request.query or ""
    tokens, identifiers = query_terms(query)
    embedded = None if identifiers else await vectors([query])
    semantic = (
        "exact_identifier"
        if identifiers
        else "hybrid"
        if embedded
        else "unavailable"
        if settings.archive_embeddings_enabled
        else "disabled"
    )
    result: dict[str, Any] = {
        "coverage": await coverage(db, owner, request),
        "retrieval": semantic,
        "items": [],
        "outcome": "no_supported_match",
    }
    if not tokens and not embedded:
        result["outcome"] = "insufficient_query"
        return result
    # Per-owner term selectivity varies from one identifier to nearly all
    # passages. Do not reuse the same generic scan plan across those requests.
    await db.execute(text("SET LOCAL plan_cache_mode = force_custom_plan"))
    rows = await shortlist(
        db, owner, request, tokens, identifiers, embedded[0] if embedded else None
    )
    if embedded and (not rows or any(r.similarity is None for r in rows)):
        result["retrieval"] = "partial_vectors" if rows else "no_indexed_candidates"
    candidates: dict[tuple[str, int], Window] = {}
    leads: dict[tuple[str, int], Window] = {}
    raw_terms = terms(query)
    for key, revision, index, offset, at, indexed, cosine in rows:
        found = set(indexed)
        common = tokens & found
        technical = identifiers & common
        if identifiers and not identifiers <= found:
            continue
        lexical_fraction = len(common) / max(1, len(tokens))
        all_terms = bool(raw_terms) and raw_terms <= found
        semantic_score = float(cosine or 0)
        supported = bool(
            technical
            or all_terms
            or lexical_fraction >= 0.25
            or (common and semantic_score >= 0.5)
            or semantic_score >= DISCOVERY_SEMANTIC_FLOOR
        )
        if not supported and not (request.explore and semantic_score >= DEFAULT_MIN_SOURCE_SCORE):
            continue
        score = (
            semantic_score
            + min(0.15, 0.2 * lexical_fraction)
            + 0.25 * all_terms
            + 0.3 * bool(technical)
        )
        bucket = candidates if supported else leads
        if (key, index) in bucket and bucket[key, index].score >= score:
            continue
        marker = max(technical or common, key=lambda s: (len(s), s), default="")
        match = (
            "identifier"
            if technical
            else "all_terms"
            if all_terms
            else "overlap"
            if common
            else "semantic"
        )
        bucket[key, index] = Window(key, revision, index, offset, at, marker, score, match)
    ranked = sorted(
        candidates.values(),
        key=lambda w: (
            -w.score,
            w.at.timestamp() * (1 if request.order == "oldest" else -1),
            w.key,
            w.entry,
        ),
    )
    if ranked:
        result["items"] = await citations(db, owner, ranked[: request.limit])
        result["outcome"] = "candidates_only"
    elif leads:
        # Explicit exploration only. Do not silently lower the support threshold.
        items = await citations(
            db, owner, sorted(leads.values(), key=lambda w: -w.score)[: min(request.limit, 3)]
        )
        result["unverified_leads"] = [
            {**item, "validity": "insufficient_evidence"} for item in items
        ]
    return result
