"""Review local proposals. Input is read from stdin, never a shell argument."""

import json
import os
import sys
from enum import StrEnum
from typing import Annotated, Any

import httpx
import typer

from echome.core import proposals
from echome.core.client import HubClient
from echome.core.config import Config


class Action(StrEnum):
    LIST = "list"
    ADD = "add"
    SHOW = "show"
    EDIT = "edit"
    REJECT = "reject"
    APPROVE = "approve"


def _input() -> str:
    data = sys.stdin.buffer.read(1602)
    if len(data) > 1601:
        raise ValueError("Draft too large")
    return data.decode("utf-8").strip()


def proposal(
    action: Annotated[Action, typer.Argument()],
    identifier: Annotated[str | None, typer.Argument()] = None,
    revision: Annotated[str | None, typer.Option(help="Revision returned by show or edit")] = None,
    project: Annotated[str | None, typer.Option(help="Existing project for approval")] = None,
    globally: Annotated[bool, typer.Option("--global", help="Approve for all projects")] = False,
) -> None:
    """Manage private drafts. Only approve contacts the Hub. Use stdin for add/edit."""
    if action == "approve" and ((project is not None) == globally):
        raise typer.BadParameter("Choose exactly one of --project or --global.")
    if action != "approve" and (project is not None or globally):
        raise typer.BadParameter("Only approve accepts a destination.")
    if (action in {"list", "add"}) != (identifier is None):
        raise typer.BadParameter("Only show, edit, reject and approve require an ID.")
    if action in {"approve", "edit", "reject"} and not revision:
        raise typer.BadParameter("Inspect the draft with show and supply --revision.")
    result: Any
    try:
        config = Config.load()
        incoming = _input() if action in {"add", "edit"} else ""
        with proposals.inbox(config) as directory:
            if action == "list":
                result = [
                    proposals.read(directory, path.stem).model_dump(mode="json", exclude={"text"})
                    for path in sorted(directory.glob("*.json"))
                ]
            elif action == "add":
                item = proposals.propose(directory, incoming, os.getcwd(), "manual")
                result = {"id": item.id, "revision": item.revision}
            else:
                assert identifier is not None
                item = proposals.read(directory, identifier, revision)
                if action in {"show", "edit"}:
                    if action == "edit":
                        item = proposals.revise(directory, item, incoming)
                    result = {**item.model_dump(mode="json"), "revision": item.revision}
                else:
                    result = {"status": "rejected"}
                    if action == "approve":
                        result = proposals.approve(HubClient(config), item, project)
                    proposals.discard(directory, item)
    except (OSError, ValueError, KeyError, TypeError, httpx.HTTPError):
        typer.echo(
            "Proposal not completed. Check account, input, revision and existing entries.", err=True
        )
        raise typer.Exit(1) from None
    typer.echo(json.dumps(result, ensure_ascii=False))
