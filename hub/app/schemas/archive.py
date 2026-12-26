"""Closed input contracts for explicit, scoped archive operations."""

import base64
import hashlib
import json
import re
from datetime import datetime
from typing import Annotated, Any, Literal, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)


def _explicit_time(value: Any) -> Any:
    # Reject epoch seconds (including a bare year) before datetime coercion.
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}[Tt ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:[zZ]|[+-]\d{2}:?\d{2})", value
    ):
        raise ValueError("expected ISO date and time with zone")
    return value


Stamp = Annotated[AwareDatetime, BeforeValidator(_explicit_time)]
Key = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9:._-]{0,159}$")]
Identity = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")]
Digest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
Label = Annotated[str, StringConstraints(min_length=1, max_length=128, pattern=r"\S")]
Revision = Annotated[int, Field(strict=True, ge=1, le=2147483647)]
LabelList = Annotated[list[Label], Field(max_length=24)]
Kind = Literal["chat", "journal", "document", "event", "fact", "insight"]
Role = Literal["user", "assistant", "author", "tool", "quote", "unknown", "derived"]
SOURCES = frozenset({"chat", "journal", "document"})
TIMELINE_LITERAL_LIMIT = 80


def checksum(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Grant(Input):
    sha256: Digest
    owner: Identity
    actor: Identity
    role: Literal["owner", "reader", "member"]
    expires_at: Stamp


class Labels(Input):
    people: LabelList = []
    topics: LabelList = []
    devices: LabelList = []
    projects: LabelList = []


class Origin(Input):
    system: Identity
    native_id: Annotated[str, StringConstraints(min_length=1, max_length=256)]
    # A locator is inert text, never a URL to fetch or a path to open.
    locator: str | None = Field(default=None, max_length=512)
    timezone: Label | None = None


class Entry(Input):
    id: Key
    at: Stamp
    role: Role
    author: Label | None = None
    model: Label | None = None
    anchor: str | None = Field(default=None, max_length=512)
    turn: Key | None = None
    quoted_from: Label | None = None
    text: str = Field(min_length=1, max_length=500_000, pattern=r"\S")

    @model_validator(mode="after")
    def attribution(self) -> Self:
        if self.quoted_from and self.role != "quote":
            raise ValueError("mark reported speech as a quote")
        return self


class Evidence(Input):
    key: Key
    revision: Revision
    entry: Key


class Attachment(Input):
    filename: str = Field(min_length=1, max_length=240, pattern=r"^[^/\\\x00-\x1f]+$")
    media_type: str = Field(default="application/octet-stream", max_length=128)
    digest: Digest
    entry: Key | None = None

    @model_validator(mode="after")
    def filename_safe(self) -> Self:
        if self.filename in {".", ".."}:
            raise ValueError("invalid attachment name")
        return self


class Blob(Input):
    digest: Digest
    content_b64: str = Field(min_length=4, max_length=7_000_000, repr=False)

    def decode(self) -> bytes:
        raw = base64.b64decode(self.content_b64, validate=True)
        if hashlib.sha256(raw).hexdigest() != self.digest:
            raise ValueError("attachment checksum mismatch")
        return raw


class Record(Input):
    key: Key
    kind: Kind
    title: str = Field(min_length=1, max_length=240, pattern=r"\S")
    occurred_at: Stamp
    until: Stamp | None = None
    labels: Labels = Labels()
    origin: Origin | None = None
    entries: list[Entry] = Field(default_factory=list, max_length=2048)
    attachments: list[Attachment] = Field(default_factory=list, max_length=16)
    # Derived claims never replace attributed text.
    summary: str | None = Field(default=None, max_length=4000, pattern=r"\S")
    status: (
        Literal[
            "reported", "proposal", "confirmed", "verified", "inferred", "disputed", "withdrawn"
        ]
        | None
    ) = None
    evidence: list[Evidence] = Field(default_factory=list, max_length=64)
    unknowns: LabelList = []
    state_key: Key | None = None

    @model_validator(mode="after")
    def shape(self) -> Self:
        if self.until and self.until <= self.occurred_at:
            raise ValueError("empty or inverted time interval")
        if self.kind in SOURCES:
            if not self.origin or not self.entries:
                raise ValueError("sources require origin and attributed text")
            if any([self.status, self.summary, self.state_key, self.evidence, self.unknowns]):
                raise ValueError("source cannot also be a derived claim")
            ids = {e.id for e in self.entries}
            if len(ids) != len(self.entries) or any(e.role == "derived" for e in self.entries):
                raise ValueError("duplicate or derived source entry")
            if any(a.entry and a.entry not in ids for a in self.attachments):
                raise ValueError("unknown attachment entry")
        else:
            if self.origin or self.entries or self.attachments:
                raise ValueError("derived records cannot contain original material")
            if not self.summary or not self.status or not self.evidence:
                raise ValueError("missing claim, provenance or status")
            if (self.kind == "fact") != bool(self.state_key):
                raise ValueError("only facts must have state_key")
            if (self.status == "inferred") != (
                self.kind == "insight" and self.status != "withdrawn"
            ):
                raise ValueError("personal inferences belong in a separate insight")
            refs = {(r.key, r.revision, r.entry) for r in self.evidence}
            if len(refs) != len(self.evidence):
                raise ValueError("duplicate evidence")
        return self


class Batch(Input):
    records: list[Record] = Field(min_length=1, max_length=128)
    blobs: list[Blob] = Field(default_factory=list, max_length=32)
    plan: Digest | None = None

    @model_validator(mode="after")
    def unique_keys(self) -> Self:
        if len({r.key for r in self.records}) != len(self.records):
            raise ValueError("one revision per key in a batch")
        if len({b.digest for b in self.blobs}) != len(self.blobs):
            raise ValueError("duplicate binary")
        return self


class Read(Input):
    action: Literal[
        "recall",
        "get",
        "browse",
        "timeline",
        "state",
        "history",
        "inbox",
        "receipts",
        "audit",
        "status",
    ]
    query: str | None = Field(default=None, min_length=1, max_length=1024, pattern=r"\S")
    key: Key | None = None
    revision: Revision | None = None
    entry: Key | None = None
    state_key: Key | None = None
    kind: Kind | None = None
    role: Role | None = None
    author: Label | None = None
    labels: Labels = Labels()
    after: Stamp | None = None
    before: Stamp | None = None
    as_of: Stamp | None = None
    known_at: Stamp | None = None
    facet: Literal["people", "topics", "devices", "projects", "month", "kind"] | None = None
    expected_sources: list[Literal["chat", "journal", "document"]] = Field(
        default_factory=list, max_length=3
    )
    unassigned: bool = False
    explore: bool = False
    unread: bool = False
    offset: int = Field(default=0, ge=0, le=10_000_000)
    limit: int = Field(default=5, ge=1, le=20)
    surrounding: int = Field(default=0, ge=0, le=3)
    order: Literal["newest", "oldest"] = "newest"

    @model_validator(mode="after")
    def applicable(self) -> Self:
        if self.after and self.before and self.after >= self.before:
            raise ValueError("invalid time filter")
        if self.action == "recall" and not self.query:
            raise ValueError("recall needs a query")
        if self.action == "timeline" and self.query and len(self.query) > TIMELINE_LITERAL_LIMIT:
            raise ValueError("timeline requires a short literal phrase")
        if self.action in {"get", "history"} and not self.key:
            raise ValueError("missing key")
        if self.action == "state" and not self.state_key:
            raise ValueError("missing state key")
        filters = {"labels", "kind", "after", "before", "unassigned", "order", "expected_sources"}
        allowed = {
            "recall": filters | {"query", "role", "author", "key", "limit", "explore"},
            "get": {"key", "revision", "entry", "surrounding", "offset"},
            "browse": filters | {"facet", "offset", "limit", "query"},
            "timeline": filters | {"query", "offset", "limit", "role", "author", "key"},
            "history": {"key", "offset", "limit"},
            "state": {"state_key", "as_of", "known_at"},
            "inbox": {"query", "unread", "offset", "limit"},
            "receipts": {"offset", "limit", "key"},
            "audit": {"offset", "limit"},
            "status": set(),
        }
        if self.model_fields_set - {"action"} - allowed[self.action]:
            raise ValueError("unused filters are unsafe")
        return self


class Publish(Input):
    key: Key
    revision: Revision
    recipient: Identity
    summary: str = Field(min_length=1, max_length=480, pattern=r"\S")
    triggers: list[Label] = Field(min_length=1, max_length=12)
    expires_at: Stamp


class NoticeRef(Input):
    notice_id: Digest


class Cursor(Input):
    after: int = Field(default=0, ge=0, le=2**63 - 1)
    through: int | None = Field(default=None, ge=0, le=2**63 - 1)


class FileRequest(Input):
    key: Key
    revision: Revision
    digest: Digest


class Snapshot(Input):
    position: int = Field(ge=1, le=2**63 - 1)
    record: Record
    revision: Revision
    recorded_at: Stamp
    batch: Digest
    digest: Digest
    blobs: list[Blob] = Field(default_factory=list, max_length=16)


class Restore(Input):
    snapshot: Snapshot
    seal: Digest
