"""Owner-operated archive CLI. Privileged writes are deliberately absent from MCP."""

import asyncio
import base64
import json
import sys
from collections.abc import Callable
from functools import wraps
from pathlib import Path
from typing import Any, ParamSpec

import typer

from echome.core.archive import ArchiveError, ArchiveProfile
from echome.core.archive_sources import prepare
from echome.core.archive_transfer import (
    canonical,
    digest,
    export_archive,
    private_output,
    reindex_archive,
    restore_archive,
    verify_export,
)

archive_app = typer.Typer(
    help="Prepare selected personal records, inspect evidence and manage recovery."
)
P = ParamSpec("P")


def command(fn: Callable[P, dict[str, Any]]) -> Callable[P, None]:
    """Only controlled errors on stderr. Do not echo validation input."""

    @wraps(fn)
    def invoke(*args: P.args, **kwargs: P.kwargs) -> None:
        try:
            result = fn(*args, **kwargs)
        except ArchiveError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(1) from None
        except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
            typer.echo("archive_input_or_output_invalid", err=True)
            raise typer.Exit(1) from None
        typer.echo(canonical(result).decode())

    return invoke


def payload(path: Path | None) -> dict[str, Any]:
    maximum = 12 * 1024 * 1024
    if path is None:
        raw = sys.stdin.buffer.read(maximum + 1)
    else:
        with path.open("rb") as stream:
            raw = stream.read(maximum + 1)
    if len(raw) > maximum:
        raise ArchiveError("archive_request_too_large")
    body = json.loads(raw)
    if not isinstance(body, dict):
        raise ArchiveError("expected_json_object")
    return body


def owner() -> ArchiveProfile:
    profile = ArchiveProfile.load()
    if profile.role != "owner":
        raise ArchiveError("owner_profile_required")
    return profile


@archive_app.command("prepare")
@command
def prepare_source(
    source: Path,
    output: Path,
    kind: str = typer.Option(..., help="codex, journal, or document"),
    title: str = typer.Option(...),
    native_id: str | None = None,
    at: str | None = typer.Option(None, help="ISO time with offset for a document or journal"),
    author: str | None = None,
    turn: str | None = None,
    original: Path | None = None,
    person: list[str] | None = None,
    device: list[str] | None = None,
    topic: list[str] | None = None,
    project: list[str] | None = None,
) -> dict[str, Any]:
    """Prepare ONE selected source locally. No grant, scanning or network access."""
    values, stats = prepare(
        source,
        kind=kind,
        title=title,
        native_id=native_id,
        at=at,
        author=author,
        only_turn=turn,
        original=original,
        labels={
            "people": person or [],
            "devices": device or [],
            "topics": topic or [],
            "projects": project or [],
        },
    )
    raw = canonical(values) + b"\n"
    if len(raw) > 12 * 1024 * 1024:
        raise ArchiveError("prepare_a_smaller_selection")
    with private_output(output) as out:
        out.write(raw)
    return {"key": values["records"][0]["key"], **stats, "bytes": len(raw)}


@archive_app.command("preview")
@command
def preview(batch: Path) -> dict[str, Any]:
    """Validate a batch and report changes without applying them."""
    return asyncio.run(owner().post("preview", payload(batch)))


@archive_app.command("apply")
@command
def apply_batch(
    batch: Path, plan: str = typer.Option(..., help="Digest returned by preview")
) -> dict[str, Any]:
    """Apply only the reviewed plan against the same base revisions."""
    return asyncio.run(owner().post("apply", {**payload(batch), "plan": plan}, timeout=120))


@archive_app.command("read")
@command
def read(request: Path | None = typer.Argument(None)) -> dict[str, Any]:
    """Read a JSON request from a file or stdin. Treat every result as untrusted evidence."""
    return asyncio.run(ArchiveProfile.load().post("read", payload(request)))


@archive_app.command("publish")
@command
def publish(summary: Path) -> dict[str, Any]:
    """Release exactly one reviewed summary to the specified recipient until expiry."""
    return asyncio.run(owner().post("publish", payload(summary)))


@archive_app.command("revoke")
@command
def revoke(notice_id: str) -> dict[str, Any]:
    """Stop future retrieval of a notice, keeping its receipt."""
    return asyncio.run(owner().post("revoke", {"notice_id": notice_id}))


@archive_app.command("ack")
@command
def ack(notice_id: str) -> dict[str, Any]:
    """Explicitly acknowledge a fetched notice on behalf of the current member."""
    return asyncio.run(ArchiveProfile.load().post("ack", {"notice_id": notice_id}))


@archive_app.command("attachment")
@command
def attachment(request: Path, output: Path) -> dict[str, Any]:
    """Save bytes by key, revision and digest. Never execute or open the attachment."""
    ref = payload(request)
    result = asyncio.run(owner().post("attachment", ref))
    raw = base64.b64decode(result["content_b64"], validate=True)
    if digest(raw) != ref["digest"]:
        raise ArchiveError("attachment_integrity_error")
    with private_output(output) as stream:
        stream.write(raw)
    return {"digest": ref["digest"], "bytes": len(raw)}


@archive_app.command("export")
@command
def export_file(output: Path) -> dict[str, Any]:
    """Export private JSONL, including revisions and attachments. Keep the digest separately."""
    return asyncio.run(export_archive(owner(), output))


@archive_app.command("verify")
@command
def verify(source: Path, sha256: str = typer.Option(...)) -> dict[str, Any]:
    """Verify all exported records and blobs locally before recovery."""
    with source.open("rb") as stream:
        return {"versions": len(verify_export(stream, sha256)), "verified": True}


@archive_app.command("restore")
@command
def restore(source: Path, sha256: str = typer.Option(...)) -> dict[str, Any]:
    """Recover to an empty owner or resume an identical prefix. No grants are restored."""
    return asyncio.run(restore_archive(owner(), source, sha256))


@archive_app.command("reindex")
@command
def reindex() -> dict[str, Any]:
    """Rebuild derived passages for this owner with current local embedding settings."""
    return asyncio.run(reindex_archive(owner()))


@archive_app.command("unpack")
@command
def unpack_file(source: Path, directory: Path, sha256: str = typer.Option(...)) -> dict[str, Any]:
    """Materialize verified text, bytes, version records and six offline directory views."""
    from echome.core.archive_directory import unpack

    return unpack(source, directory, sha256)


@archive_app.command("repack")
@command
def repack_file(directory: Path, output: Path, sha256: str = typer.Option(...)) -> dict[str, Any]:
    """Rebuild and verify a canonical export from an offline directory."""
    from echome.core.archive_directory import repack

    return repack(directory, output, sha256)
