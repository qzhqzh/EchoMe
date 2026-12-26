"""Compare raw evidence retrieval, using only the public synthetic fixture.

Never points at a real archive by default. OpenViking must be a dedicated local
test instance with an OpenAI-compatible bridge to the same embedding model.
The ranking test measures evidence coverage, not correctness of an LLM answer.
"""

import argparse
import hashlib
import json
import math
import statistics
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

FIXTURE = Path(__file__).with_name("fixtures") / "archive_recall_zh.json"
Retriever = Callable[[str], list[tuple[int, float]]]


def retrieve_viking(client: httpx.Client, entries: list[str]) -> Retriever:
    base = "viking://resources/lab" + uuid.uuid4().hex[:12]

    def post(action: str, **payload: Any) -> dict[str, Any]:
        r = client.post("/api/v1/" + action, json=payload)
        r.raise_for_status()
        body = r.json()
        if body["status"] != "ok":
            raise RuntimeError(f"OpenViking failed {action}")
        return dict(body["result"])

    post("fs/mkdir", uri=base)
    files = {f"{base}/m{i:03d}.md": i for i in range(len(entries))}
    for uri, index in files.items():
        written = post(
            "content/write",
            uri=uri,
            content=entries[index],
            mode="create",
            processing_mode="vectors_only",
            wait=True,
        )
        if written.get("vector_status") != "complete":
            raise RuntimeError(f"Missing OpenViking vector {index}")
        r = client.get("/api/v1/content/read", params={"uri": uri})
        r.raise_for_status()
        if r.json().get("result") != entries[index]:
            raise RuntimeError(f"Source mismatch for {index}")

    def find(task: str) -> list[tuple[int, float]]:
        found = post("search/find", query=task, target_uri=base, limit=5, score_threshold=0)
        return [
            (files[hit["uri"]], hit["score"]) for hit in found["resources"] if hit["uri"] in files
        ]

    return find


def retrieve_cosine(client: httpx.Client, entries: list[str]) -> Retriever:
    def embed(texts: list[str]) -> list[list[float]]:
        r = client.post("/embed", json={"texts": texts})
        r.raise_for_status()
        out = r.json()["embeddings"]
        if len(out) != len(texts) or any(len(vec) != 1024 for vec in out):
            raise RuntimeError("Embedding size mismatch")
        return [[x / norm for x in v] for v in out if (norm := math.hypot(*v))]

    matrix = [v for i in range(0, len(entries), 8) for v in embed(entries[i : i + 8])]
    if len(matrix) != len(entries):
        raise RuntimeError("Missing embeddings")

    def find(task: str) -> list[tuple[int, float]]:
        q = embed([task])[0]
        return sorted(
            [(i, sum(a * b for a, b in zip(q, v, strict=True))) for i, v in enumerate(matrix)],
            key=lambda item: -item[1],
        )[:5]

    return find


def retrieve_archive(client: httpx.Client, entries: list[str]) -> Retriever:
    def post(operation: str, **payload: Any) -> dict[str, Any]:
        response = client.post("/api/v1/archive/" + operation, json=payload)
        if response.status_code != 200:
            raise RuntimeError(f"Archive {operation} failed: {response.status_code}")
        return dict(response.json()["data"])

    at = "2020-01-01T12:00:00+08:00"
    key = "synthetic-" + hashlib.sha256(json.dumps(entries).encode()).hexdigest()[:16]
    batch = {
        "records": [
            {
                "key": key,
                "kind": "chat",
                "title": "Synthetic",
                "occurred_at": at,
                "origin": {"system": "benchmark", "native_id": key},
                "entries": [
                    {"id": f"m{i}", "role": "unknown", "at": at, "text": text}
                    for i, text in enumerate(entries)
                ],
            }
        ]
    }
    plan = post("preview", **batch)
    size = post("read", action="status")["versions"]
    if size and not (size == 1 and plan["changes"][0]["action"] == "unchanged"):
        raise RuntimeError("Only use a dedicated empty benchmark namespace")
    post("apply", **batch, plan=plan["plan"])
    for i, text in enumerate(entries):
        item = post("read", action="get", key=key, revision=1, entry=f"m{i}")
        if item["entry"]["text"] != text:
            raise RuntimeError(f"Snapshot mismatch for {i}")

    def find(task: str) -> list[tuple[int, float]]:
        result = post("read", action="recall", query=task, limit=5)
        if result["retrieval"] in {"unavailable", "partial_vectors"}:
            raise RuntimeError("Unreliable comparison: embedding unavailable")
        return [(int(item["ref"]["entry"][1:]), item["score"]) for item in result["items"]]

    return find


def evaluate(find: Retriever, data: dict[str, Any]) -> dict[str, Any]:
    rows = []
    for query, answers in [*data["take"], *((q, []) for q in data["absent"])]:
        start = time.perf_counter()
        found = find(query)
        elapsed = round((time.perf_counter() - start) * 1000, 2)
        ids = [i for i, _ in found]
        rows.append(
            {
                "query": query,
                "targets": answers,
                "found": found,
                "first_relevant": next((p + 1 for p, i in enumerate(ids) if i in answers), None),
                "complete": set(answers) <= set(ids) if answers else not ids,
                "ms": elapsed,
            }
        )
    positive = [r for r in rows if r["targets"]]
    times = sorted(row["ms"] for row in rows)
    return {
        "summary": {
            "positive": len(positive),
            "at_one": sum(r["first_relevant"] == 1 for r in positive),
            "at_five": sum(r["first_relevant"] is not None for r in positive),
            "all_at_five": sum(r["complete"] for r in positive),
            "empty_controls": len(rows) - len(positive),
            "controls_without_candidates": sum(r["complete"] for r in rows if not r["targets"]),
            "median_ms": round(statistics.median(times), 2),
            "p95_ms": times[math.ceil(0.95 * len(times)) - 1],
        },
        "rows": rows,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("engine", choices=["cosine", "openviking", "archive"])
    parser.add_argument("--test-profile", type=Path, help="Synthetic, isolated owner profile only")
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--holdout", action="store_true")
    args = parser.parse_args()
    source = FIXTURE.with_name("archive_recall_holdout_zh.json") if args.holdout else FIXTURE
    data = json.loads(source.read_text())
    create = {
        "openviking": retrieve_viking,
        "cosine": retrieve_cosine,
        "archive": retrieve_archive,
    }[args.engine]
    with httpx.Client(
        base_url=f"http://127.0.0.1:{args.port}", trust_env=False, timeout=60
    ) as client:
        if args.engine == "archive":
            from echome.core.archive import ArchiveProfile

            if not args.test_profile:
                parser.error("--test-profile required")
            profile = ArchiveProfile.load(args.test_profile)
            if profile.role != "owner" or profile.url != str(client.base_url).rstrip("/"):
                parser.error("URL or role mismatch")
            client.headers["authorization"] = "Bearer " + profile.token
        start = time.perf_counter()
        find = create(client, data["entries"])
        index_seconds = round(time.perf_counter() - start, 3)
        report = evaluate(find, data)
    report.update(
        engine=args.engine,
        index_seconds=index_seconds,
        corpus_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
    )
    args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    print(args.engine, report["summary"])


if __name__ == "__main__":
    main()
