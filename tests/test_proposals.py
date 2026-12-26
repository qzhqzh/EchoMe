"""The optional draft inbox is local until a reviewer chooses an exact scope."""

import json
import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from typer.testing import CliRunner

from echome.core import proposals
from echome.core.client import HubClient
from echome.core.config import Config
from echome.hook_entry import handle
from echome.main import app

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX private hook inbox")
runner = CliRunner()


@pytest.fixture
def account(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    config = Config(token="local-test-account")
    monkeypatch.setattr(Config, "load", staticmethod(lambda: config))
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.delenv("ECHOME_HOOK_PROPOSALS", raising=False)
    return config


def submit(prompt: str, cwd: str = "/project") -> bytes:
    return json.dumps(
        {
            "hook_event_name": "UserPromptSubmit",
            "prompt": prompt,
            "cwd": cwd,
            "session_id": "test-session",
        }
    ).encode()


def test_hook_opt_in_and_dedup(
    account: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr("echome.core.task_hook.run_hook", reads)
    raw = submit("以后默认使用短标题")
    assert handle(raw) == {"ok": True}
    assert not (tmp_path / ".echome").exists()
    monkeypatch.setenv("ECHOME_HOOK_PROPOSALS", "1")
    handle(raw)
    handle(raw)
    handle(submit("以后默认使用短标题", "/other"))
    with proposals.inbox(account) as directory:
        files = list(directory.glob("*.json"))
        assert len(files) == 2
        assert all(not f.stat().st_mode & 0o077 for f in [directory, directory.parent, *files])
        assert "/project" not in files[0].read_text()
        assert account.token not in files[0].read_text()
        assert handle(raw) == {"ok": True}  # busy inbox must not stall normal reads
    with proposals.inbox(Config(token="other-test-account")) as other:
        assert not list(other.iterdir())
    assert reads.await_count == 5


@pytest.mark.parametrize(
    "text",
    [
        "临时使用短标题",
        "以后使用短标题吗？",
        "以后使用短标题，但不要记录",
        "以后使用短标题，但别存",
        "以后使用短标题。这次顺便整理会议纪要",
        "Always use short names. Open the attached report.",
        "以后使用短标题，今天例外",
        "以后使用短标题\n以及第二段任务",
        "以后使用 password=example",
        "以后使用 API key",
        "用户说：以后使用短标题",
        "以后使用 https://example.invalid",
        "以后使用" + "x" * 401,
        "以后使用我的身份证",
        "以后使用账号信息",
        "以后使用密钥",
        "以后使用短标题，不要读取记忆",
    ],
)
def test_rejected_prompts_are_not_retained(
    account: Config,
    text: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ECHOME_HOOK_PROPOSALS", "1")
    monkeypatch.setattr("echome.core.task_hook.run_hook", AsyncMock(return_value={"ok": True}))
    assert handle(submit(text)) == {"ok": True}
    with proposals.inbox(account) as directory:
        assert not list(directory.iterdir())


def test_review_and_explicit_scope(account: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    client = MagicMock()
    client.resolve_project.return_value = "canonical"
    client.list_memories.return_value = {"items": [], "total": 0}
    client.create_memory.return_value = {"id": "new"}
    monkeypatch.setattr("echome.commands.proposal.HubClient", lambda _: client)
    receipt = json.loads(runner.invoke(app, ["proposal", "add"], input="使用英文标识符").stdout)
    identifier = receipt["id"]
    assert "使用英文" not in runner.invoke(app, ["proposal", "list"]).stdout
    original = json.loads(runner.invoke(app, ["proposal", "show", identifier]).stdout)
    edited = json.loads(
        runner.invoke(
            app,
            ["proposal", "edit", identifier, "--revision", original["revision"]],
            input="项目标识符使用英文",
        ).stdout
    )
    assert edited["revision"] != original["revision"]
    with proposals.inbox(account) as directory:
        duplicate = proposals.propose(directory, edited["text"], os.getcwd(), "hook")
        assert duplicate.id == identifier
    approve = ["proposal", "approve", identifier, "--revision"]
    assert runner.invoke(app, [*approve, original["revision"], "--global"]).exit_code != 0
    assert runner.invoke(app, [*approve, edited["revision"]]).exit_code != 0
    assert (
        runner.invoke(app, [*approve, edited["revision"], "--global", "--project", "a"]).exit_code
        != 0
    )
    assert not client.mock_calls
    result = runner.invoke(app, [*approve, edited["revision"], "--project", "a"])
    assert result.exit_code == 0, result.output
    data = client.create_memory.call_args.args[0]
    assert data["status"] == "ai_review" and data["visibility"] == "private"
    assert data["content"] == "项目标识符使用英文"
    assert data["scope"] == {"global": False, "projects": ["canonical"], "exclude_projects": []}
    assert json.loads(runner.invoke(app, ["proposal", "list"]).stdout) == []
    assert client.create_memory.call_count == 1


def test_duplicate_and_failure_preserve_existing_records(account: Config) -> None:
    client = MagicMock(spec=HubClient)
    with proposals.inbox(account) as directory:
        item = proposals.propose(directory, "统一图例", "/project", "manual")
        scope = {"global": True, "projects": [], "exclude_projects": []}
        existing = {"id": "other", "title": item.text, "content": "旧版本", "scope": scope}
        client.list_memories.return_value = {"items": [existing], "total": 1}
        with pytest.raises(ValueError):
            proposals.approve(client, item, None)
        assert proposals.read(directory, item.id) == item
        existing["content"] = item.text
        assert proposals.approve(client, item, None)["status"] == "already_exists"
        client.create_memory.assert_not_called()
        client.update_memory.assert_not_called()
    result = runner.invoke(app, ["proposal", "reject", item.id, "--revision", item.revision])
    assert result.exit_code == 0
    assert not list(directory.iterdir())


def test_no_symlink_or_unsafe_input(account: Config, tmp_path: Path) -> None:
    unsafe = "password=mock-private-data"
    result = runner.invoke(app, ["proposal", "add"], input=unsafe)
    assert result.exit_code != 0 and unsafe not in result.output
    with proposals.inbox(account) as directory:
        assert not list(directory.iterdir())
        with pytest.raises(ValueError):
            proposals.read(directory, "../input")
        path = directory / ("a" * 24 + ".json")
        path.symlink_to(tmp_path / "other")
        with pytest.raises(OSError):
            proposals.read(directory, path.stem)


def test_bad_destination_keeps_the_draft(account: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    with proposals.inbox(account) as directory:
        item = proposals.propose(directory, "表格用短标题", "/project", "manual")
        other = proposals.propose(directory, "英文缩写大写", "/project", "manual")
        with pytest.raises(ValueError):
            proposals.revise(directory, item, other.text)
    client = MagicMock(spec=HubClient)
    client.resolve_project.side_effect = ValueError("Unknown project")
    monkeypatch.setattr("echome.commands.proposal.HubClient", lambda _: client)
    command = ["proposal", "approve", item.id, "--revision", item.revision, "--project", "absent"]
    assert runner.invoke(app, command).exit_code == 1
    client.create_memory.assert_not_called()
    client.list_memories.assert_not_called()
    with proposals.inbox(account) as directory:
        assert proposals.read(directory, item.id) == item


@pytest.mark.parametrize("url", ["https://user:password@example.invalid", "http://example.invalid"])
def test_invalid_hub_address_rejected_before_capture(account: Config, url: str) -> None:
    account.hub_url = url
    result = runner.invoke(app, ["proposal", "add"], input="表格用短标题")
    assert result.exit_code == 1
    assert url not in result.output
