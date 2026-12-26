"""Dedicated archive transport. Never fall back to a Hub bearer or follow redirects."""

import os
import re
import stat
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field

PROFILE_ENV = "ECHOME_ARCHIVE_PROFILE"


class ArchiveError(Exception):
    """Safe to report without disclosing archive content or the grant."""


class ArchiveProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    url: str = Field(pattern=r"^http://(?:127\.0\.0\.1|\[::1\]):[0-9]{1,5}$")
    token: str = Field(pattern=r"^eca_[A-Za-z0-9_-]{43,128}$", repr=False)
    role: Literal["owner", "reader", "member"]
    member_hints: bool = False

    @classmethod
    def load(cls, path: Path | None = None) -> "ArchiveProfile":
        file = path or Path(os.environ.get(PROFILE_ENV, ""))
        if not file.is_absolute() or not hasattr(os, "O_NOFOLLOW"):
            raise ArchiveError("archive_profile_required")
        try:
            fd = os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as f:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode) or st.st_mode & 0o077 or st.st_uid != os.geteuid():
                    raise ValueError
                if st.st_size > 8192:
                    raise ValueError
                return cls.model_validate_json(f.read(8193))
        except (OSError, ValueError):
            raise ArchiveError("archive_profile_invalid") from None

    async def post(
        self,
        operation: str,
        body: dict[str, Any],
        *,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        if not re.fullmatch("[a-z]+", operation):
            raise ArchiveError("archive_operation_invalid")
        try:
            async with httpx.AsyncClient(
                trust_env=False, timeout=timeout, follow_redirects=False
            ) as client:
                response = await client.post(
                    f"{self.url}/api/v1/archive/{operation}",
                    json=body,
                    headers={"Authorization": "Bearer " + self.token},
                )
            value = response.json()
            if not isinstance(value, dict):
                raise ArchiveError("invalid_archive_response")
            if response.status_code != 200:
                code = value.get("detail")
                if isinstance(code, str) and re.fullmatch("[a-z_]{1,64}", code):
                    raise ArchiveError(code)
                raise ArchiveError("archive_request_failed")
            data = value.get("data")
            if value.get("archive") != "echome.archive.v1" or not isinstance(data, dict):
                raise ArchiveError("invalid_archive_response")
            return data
        except (httpx.HTTPError, ValueError, OSError):
            raise ArchiveError("archive_unavailable") from None
