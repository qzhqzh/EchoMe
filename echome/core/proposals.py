"""Private, opt-in drafts. Only an explicit, revision-bound review can contact the Hub."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from echome.core.client import HubClient
from echome.core.config import Config
from echome.core.gate_safety import contains_sensitive_input, validate_provider_url
from echome.core.hook_freshness import classify_freshness
from echome.core.memory_gate import GateRequest, _rule_decision

_ID = re.compile(r"[a-f0-9]{24}")
_NO_CAPTURE = re.compile(
    r"(?:不要|不必|别|禁止|不用|无需|不许|不能).{0,12}(?:记|存|留档|写入)"
    r"|(?:do not|don['’]t|never)\s+(?:store|save|remember|record|retain|memorize)"
    r"|(?:密码|密钥|凭据|身份证|银行卡|账号|口令|手机号|私钥|授权|免确认)"
    r"|\b(?:password|secret|credential|token|api[ _-]?key|authorize)\b"
    r"|https?://|\b\d{7,}\b|[^\s]+@[^\s]+",
    re.I,
)


def _key(*parts: str) -> str:
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()[:24]


def _clean(value: str) -> str:
    value = value.strip()
    if (
        not value
        or not value.isprintable()
        or contains_sensitive_input(value)
        or _NO_CAPTURE.search(value)
        or classify_freshness(value) == "skip"
    ):
        raise ValueError("Unsuitable draft")
    return value


class Proposal(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    id: str = Field(pattern=r"^[a-f0-9]{24}$")
    source: Literal["hook", "manual"]
    origin: str = Field(pattern=r"^[a-f0-9]{24}$")
    created_at: datetime
    text: str = Field(min_length=1, max_length=400, repr=False)

    @field_validator("text")
    @classmethod
    def check_text(cls, value: str) -> str:
        return _clean(value)

    @property
    def revision(self) -> str:
        return _key(self.id, self.origin, self.source, self.text, self.created_at.isoformat())


def _private_dir(config: Config) -> Path:
    if os.name != "posix" or not config.token.strip():
        raise ValueError("Requires a configured account on Linux or macOS")
    validate_provider_url(config.hub_url)
    path = Path.home() / ".echome" / "proposals" / _key(config.hub_url, config.token)
    if any(part.is_symlink() for part in (path, *path.parents)):
        raise ValueError("Invalid proposal directory")
    for directory in (path.parent, path):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = directory.stat()
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise ValueError("Proposal directory is not private")
    return path


@contextmanager
def inbox(config: Config) -> Iterator[Path]:
    """Never hold up a prompt while another process is reviewing the inbox."""
    path = _private_dir(config)
    import fcntl

    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield path
    finally:
        os.close(fd)


def _path(directory: Path, identifier: str) -> Path:
    if not _ID.fullmatch(identifier):
        raise ValueError("Invalid identifier")
    return directory / f"{identifier}.json"


def read(directory: Path, identifier: str, revision: str | None = None) -> Proposal:
    path = _path(directory, identifier)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) & 0o077
            or info.st_nlink != 1
        ):
            raise ValueError("Unsafe draft file")
        if info.st_size > 8192:
            raise ValueError("Oversized draft")
        item = Proposal.model_validate_json(stream.read(8192))
    if item.id != identifier or (revision is not None and item.revision != revision):
        raise ValueError("Draft changed")
    return item


def _save(directory: Path, item: Proposal) -> None:
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as tmp:
        try:
            tmp.write(item.model_dump_json().encode())
            tmp.flush()
            os.fsync(tmp.fileno())
            os.replace(tmp.name, _path(directory, item.id))
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def _matching_draft(directory: Path, origin: str, text: str) -> Proposal | None:
    # Editing keeps the ID stable, so the reviewed text may have a different hash.
    for path in directory.glob("*.json"):
        item = read(directory, path.stem)
        if item.origin == origin and item.text == text:
            return item
    return None


def propose(directory: Path, text: str, cwd: str, source: Literal["manual", "hook"]) -> Proposal:
    text = _clean(text)
    origin = _key(os.path.realpath(cwd))
    identifier = _key(origin, text)
    if _path(directory, identifier).exists():
        return read(directory, identifier)
    match = _matching_draft(directory, origin, text)
    if match is not None:
        return match
    item = Proposal(
        id=identifier, source=source, origin=origin, created_at=datetime.now(UTC), text=text
    )
    _save(directory, item)
    return item


def revise(directory: Path, item: Proposal, text: str) -> Proposal:
    updated = Proposal.model_validate({**item.model_dump(), "text": text})
    match = _matching_draft(directory, item.origin, updated.text)
    if match is not None and match.id != item.id:
        raise ValueError("Another draft already has this text")
    _save(directory, updated)
    return updated


def discard(directory: Path, item: Proposal) -> None:
    _path(directory, item.id).unlink()


def capture(event: dict[str, Any], config: Config) -> None:
    """Admit only standalone, durable statements. Never persist a conversation."""
    if event.get("hook_event_name") != "UserPromptSubmit":
        return
    text, cwd = event.get("prompt"), event.get("cwd")
    if not isinstance(text, str) or not isinstance(cwd, str) or not Path(cwd).is_absolute():
        return
    if len(text) > 400 or not text.strip() or not text.strip().isprintable():
        return
    text = _clean(text)
    if re.search(r"[。！？!?；;]\s*\S|\.\s+\S", text):
        return
    if _rule_decision(GateRequest(phase="write", text=text)) != ("propose", "explicit_long_term"):
        return
    with inbox(config) as directory:
        propose(directory, text, cwd, "hook")


def approve(client: HubClient, item: Proposal, project: str | None) -> dict[str, str]:
    """Publish precisely the reviewed text, preserving all existing records."""
    if project is not None:
        project = client.resolve_project(_clean(project))
    scope = {
        "global": project is None,
        "projects": [project] if project else [],
        "exclude_projects": [],
    }
    title = item.text[:72]
    for status in (None, "pending"):
        offset = 0
        while True:
            params: dict[str, Any] = {"limit": 200, "offset": offset}
            if status:
                params["status"] = status
            if project:
                params["project_id"] = project
            page = client.list_memories(**params)
            for existing in page["items"]:
                if existing["scope"] != scope:
                    continue
                if existing["content"].strip() == item.text:
                    return {"status": "already_exists", "id": str(existing["id"])}
                if existing["title"] == title:
                    raise ValueError("An existing title needs manual reconciliation")
            offset += len(page["items"])
            if offset >= page["total"]:
                break
            if not page["items"]:
                raise ValueError("Incomplete result")
    result = client.create_memory(
        {
            "title": title,
            "content": item.text,
            "scope": scope,
            "visibility": "private",
            "source": "ai_suggested",
            "status": "ai_review",
            "layer": "L1",
            "type": "project" if project else "context",
            "tags": ["proposal", item.source, "origin-" + item.origin],
        }
    )
    return {"status": "ai_review", "id": str(result["id"])}
