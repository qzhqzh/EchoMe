"""Replay accepts archived user messages without losing source checks."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from echome.core.config import Config
from scripts.eval_context_discovery import digest, main, source_prompt, summarize


@pytest.mark.parametrize("compressed", [False, True])
def test_native_user_only_and_reviewed_hash(tmp_path: Path, compressed: bool) -> None:
    path = tmp_path / "rollout.jsonl"

    def event(role: str) -> str:
        return json.dumps(
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": role,
                    "content": [{"text": "test"}],
                },
            }
        )

    raw = (event("assistant") + "\n" + event("user") + "\n").encode()
    if compressed:
        tool = shutil.which("zstd")
        if not tool:
            pytest.skip("Optional zstd is unavailable")
        Path(str(path) + ".zst").write_bytes(subprocess.check_output([tool, "-q", "-c"], input=raw))
    else:
        path.write_bytes(raw)
    source = {"path": str(path), "line": 2, "sha256": digest("test")}
    assert source_prompt({"source": source}) == "test"
    assert path.exists() is not compressed
    with pytest.raises(ValueError, match="native user"):
        source_prompt({"source": {**source, "line": 1}})
    with pytest.raises(ValueError, match="hash"):
        source_prompt({"source": {**source, "sha256": digest("changed")}})


def test_unavailable_queries_never_pass_as_clean_negatives() -> None:
    row = {"references": [], "expect_no_knowledge": True, "latency_ms": 1}
    report = summarize(
        [
            {**row, "knowledge_lookup": "unavailable"},
            {**row, "knowledge_lookup": "completed", "error": "timeout"},
            {
                **row,
                "knowledge_lookup": "completed",
                "references": [{"collection": "memory_index"}],
            },
            {
                **row,
                "knowledge_lookup": "completed",
                "references": [{"collection": "knowledge_refs"}],
            },
        ]
    )
    assert report["knowledge_unavailable"] == 1
    assert report["expected_empty_knowledge_cases"] == 2
    assert report["unexpected_knowledge_cases"] == 1


def test_candidate_replay_uses_read_only_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = tmp_path / "empty.json"
    report = tmp_path / "report.json"
    manifest.write_text('{"cases":[]}')
    args = [
        "eval",
        "--mode",
        "candidate",
        "--manifest",
        str(manifest),
        "--output",
        str(report),
        "--limit",
        "5",
    ]
    monkeypatch.setattr(sys, "argv", args)
    monkeypatch.setattr("scripts.eval_context_discovery.Config.load", lambda: Config())
    main()
    result = json.loads(report.read_text())
    assert result["endpoint"] == "/api/v1/context/discovery"
    assert result["limit"] == 5
    monkeypatch.setattr(sys, "argv", [*args, "--adaptive-limit", "4"])
    with pytest.raises(SystemExit, match="2"):
        main()
    monkeypatch.setattr(sys, "argv", [*args, "--endpoint", "/api/v1/context"])
    with pytest.raises(SystemExit, match="2"):
        main()


def test_memory_negatives_ignore_degraded_runs_and_knowledge_only_hits() -> None:
    row = {"expect_no_memory": True, "latency_ms": 1, "vector_available": True}
    report = summarize(
        [
            {**row, "vector_available": False, "references": []},
            {**row, "error": "adaptive_limit_not_acknowledged", "references": []},
            {**row, "references": [{"collection": "knowledge_refs"}]},
            {**row, "references": [{"collection": "memory_index"}]},
        ]
    )
    assert report["expected_empty_memory_cases"] == 2
    assert report["unexpected_memory_cases"] == 1
