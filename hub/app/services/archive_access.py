"""Operator-provisioned archive credentials, independent of the shared Hub token."""

import hashlib
import os
import re
import secrets
import stat
from datetime import UTC, datetime
from pathlib import Path

from fastapi import HTTPException
from pydantic import TypeAdapter

from app.core.config import settings
from app.schemas.archive import Grant

_GRANTS = TypeAdapter(list[Grant])
_CREDENTIAL = re.compile(r"Bearer (eca_[A-Za-z0-9_-]{43,128})", re.ASCII)


def active_grants() -> list[Grant]:
    """Fail closed. No in-process grant cache survives revocation or replacement."""
    path = Path(settings.archive_grants_file)
    if not path.is_absolute() or settings.debug:
        raise HTTPException(404, "archive_disabled")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or info.st_mode & 0o077
                or info.st_size > 256_000
            ):
                raise ValueError
            grants = _GRANTS.validate_json(stream.read(256_001))
        if len({g.sha256 for g in grants}) != len(grants):
            raise ValueError
        if len({(g.owner, g.actor) for g in grants}) != len(grants):
            raise ValueError
    except (OSError, ValueError):
        raise HTTPException(503, "archive_grants_unavailable") from None
    now = datetime.now(UTC)
    return [g for g in grants if g.expires_at > now]


def principal(authorization: str) -> Grant:
    grants = active_grants()
    match = _CREDENTIAL.fullmatch(authorization)
    if match:
        digest = hashlib.sha256(match[1].encode()).hexdigest()
        for grant in grants:
            if secrets.compare_digest(digest, grant.sha256):
                return grant
    raise HTTPException(403, "archive_not_authorized")


def permitted(grant: Grant, *roles: str) -> None:
    if grant.role not in roles:
        raise HTTPException(403, "archive_not_authorized")
