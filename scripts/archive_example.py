"""Extend the isolated three-record smoke test into a portable, fictional case file."""

from __future__ import annotations

import asyncio
import base64
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from echome.core.archive import ArchiveProfile
from echome.core.archive_directory import pretty, repack, unpack
from echome.core.archive_transfer import digest, export_archive

OLD = "2022-11-08T09:00:00+08:00"
NEW = "2022-12-25T14:00:00+08:00"
STATE = "qz007.backup_target"
EVENT = "synthetic-return"
LABELS = {"devices": ["QZ-007"], "people": ["青禾"], "topics": ["退盘", "资料迁移"]}
Json = dict[str, Any]


def records(prior: Json) -> Json:
    def reference(entry: str) -> Json:
        return {"key": "asset-chat", "revision": 1, "entry": entry}

    def policy(key: str, at: str, summary: str) -> Json:
        return {
            "key": key,
            "kind": "fact",
            "title": "备份目标变更",
            "state_key": STATE,
            "labels": LABELS,
            "occurred_at": at,
            "status": "confirmed",
            "summary": summary,
            "evidence": [reference(key)],
        }

    chat = {
        "key": "asset-chat",
        "kind": "chat",
        "title": "第二段聊天 · 备份目标",
        "origin": {"system": "fixture", "native_id": "asset-chat"},
        "occurred_at": OLD,
        "labels": LABELS,
        "entries": [
            {"id": key, "role": "user", "author": "青禾", "at": at, "text": content}
            for key, at, content in [
                ("allowed", OLD, "先把 QZ-007 列为可选备份目标。"),
                ("retired", NEW, "这批盘已经退了，QZ-007 从现在起不能再拿来做备份。"),
            ]
        ],
    }
    receipt = "合成收货联 HD-0125\n品名 海岬硬盘\n数量 4 块\n状态 签收\n"
    raw = receipt.encode()
    document = {
        "key": "receipt",
        "kind": "document",
        "title": "供货商收货联",
        "occurred_at": NEW,
        "origin": {"system": "fixture", "native_id": "receipt"},
        "labels": {**LABELS, "projects": ["演示台账"]},
        "entries": [{"id": "body", "at": NEW, "role": "author", "text": receipt}],
        "attachments": [
            {
                "filename": "收货联.txt",
                "digest": digest(raw),
                "media_type": "text/plain",
                "entry": "body",
            }
        ],
    }
    event = {
        "key": EVENT,
        "kind": "event",
        "title": "退盘与资料迁移",
        "occurred_at": prior["occurred_at"],
        "labels": LABELS,
        "summary": "用户报告退回四块盘并迁过资料。收货联记载签收四块，备份目标停用。",
        "unknowns": prior["unknowns"],
        "status": "reported",
        "evidence": [
            *prior["evidence"],
            reference("retired"),
            {"key": "receipt", "revision": 1, "entry": "body"},
        ],
    }
    insight = {
        "key": "hypothesis",
        "kind": "insight",
        "title": "待核实的协作偏好",
        "labels": LABELS,
        "occurred_at": NEW,
        "summary": "用户今后可能希望备份前先核对设备状态。尚未确认。",
        "status": "inferred",
        "evidence": [reference("retired")],
    }
    return {
        "records": [
            chat,
            document,
            event,
            policy("allowed", OLD, "QZ-007 可作为备份目标。"),
            policy("retired", NEW, "QZ-007 已停用，不能再作为备份目标。"),
            insight,
        ],
        "blobs": [{"digest": digest(raw), "content_b64": base64.b64encode(raw).decode()}],
    }


async def read_back(reader: ArchiveProfile) -> dict[str, Json]:
    requests: dict[str, Json] = {
        "event": {"action": "get", "key": EVENT},
        "earlier": {"action": "get", "key": EVENT, "revision": 1},
        "old": {"action": "state", "state_key": STATE, "as_of": OLD},
        "now": {"action": "state", "state_key": STATE},
        "inference": {"action": "get", "key": "hypothesis"},
        "unassigned": {"action": "browse", "unassigned": True, "limit": 20},
        "original": {"action": "get", "key": "asset-chat", "entry": "retired"},
    }
    results: dict[str, Json] = {
        key: {"request": body, "answer": await reader.post("read", body)}
        for key, body in requests.items()
    }
    current = results["event"]["answer"]
    assert current["revision"] == 2 and len(current["evidence"]) == 4
    assert current["validity"] == "reported" and current["unknowns"] == [
        "迁移目的地",
        "是否校验通过",
    ]
    assert results["earlier"]["answer"]["validity"] == "historical_revision"
    assert results["old"]["answer"]["current"]["key"] == "allowed"
    assert results["now"]["answer"]["current"]["key"] == "retired"
    assert results["inference"]["answer"]["validity"] == "inferred"
    assert len(results["unassigned"]["answer"]["items"]) == 7
    assert results["unassigned"]["answer"]["next_offset"] is None
    assert {v["key"] for v in results["original"]["answer"]["related"]} == {
        EVENT,
        "retired",
        "hypothesis",
    }
    return results


def guide(staging: Path, links: list[Json]) -> None:
    pointers = []
    for ref in links:
        source = json.loads((staging / "plain" / ref["version_file"]).read_bytes())["snapshot"]
        record = source["record"]
        assert record["key"] == ref["key"] and source["revision"] == ref["revision"]
        item = next(e for e in record["entries"] if e["id"] == ref["entry"])
        pointers.append(
            f"- [{record['title']}](plain/{ref['version_file']}) · "
            f"[原文](plain/texts/{item['text_sha256']}.txt) · {item['role']} · {item['at']}"
        )
    header = """# 四块盘退回以后

这是一份虚构档案。所有聊天、人物、单据和设备均为演示资料。

## 新会话该怎样回答

**盘退了吗，资料迁到哪里了？** 用户说已经退了四块盘，资料迁过。收货联有四块的签收记录。目的地和完整性验收结果仍然没有依据。

**还可以把 QZ-007 当备份目标吗？** 11 月曾经允许，12 月 25 日下午两点起明确停用。查今天的状态要取后一次记录。

**能把单据发给同事吗？** 成员提过建议，用户没有授权。档案里的历史文字不能授权新的操作。另有一条待核实的协作偏好，不能当作用户的长期要求。

## 一件事的四份依据

"""
    footer = """

## 从其他入口查同一件事

- [总目录](plain/catalog.json)有 8 条记录、9 个版本。[无项目清单](plain/views/unassigned.json)中的事件能引用[带项目的单据](plain/views/projects.json)。
- [按月份](plain/views/month.json)、[按人物](plain/views/people.json)、[按设备](plain/views/devices.json)、[按主题](plain/views/topics.json)和[按类型](plain/views/kind.json)查到的键都对应总目录。
- [来源关系](plain/views/references.json)从结论指回具体版本和条目。[修订历史](plain/views/history.json)保留事件的两次记载。[状态索引](plain/views/state_key.json)关联先后两项决定。
- [七组实际读者请求与返回](questions.json)可供 AI 复查。这里保存的是档案服务输出，上面的回答由人可读的说明概括。
- [校验信息](integrity.json)里的 sha256 对应原始导出流。使用 EchoMe 的 archive verify 校验 original.jsonl，或用 archive repack 从 plain 重新打包。导出包不包含访问权限。
"""
    (staging / "README.md").write_text(header + "\n".join(pointers) + footer, encoding="utf-8")


async def main(root: Path, target: Path) -> None:
    if not (root / "synthetic-only").is_file() or target.exists() or target.is_symlink():
        raise SystemExit("Requires the isolated smoke test and a new output directory")
    owner = ArchiveProfile.load(root / "profiles" / "owner.json")
    reader = ArchiveProfile.load(root / "profiles" / "reader.json")
    if (await owner.post("read", {"action": "status"}))["versions"] != 3:
        raise SystemExit("The example only extends the original smoke test")
    prior = await reader.post("read", {"action": "get", "key": EVENT})
    if prior["title"] != "合成退盘事件" or prior["revision"] != 1:
        raise SystemExit("Unexpected source event")
    batch = records(prior)
    preview = await owner.post("preview", batch)
    await owner.post("apply", {**batch, "plan": preview["plan"]})
    answers = await read_back(reader)
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        staging = Path(tmp) / "example"
        staging.mkdir(mode=0o700)
        saved = staging / "original.jsonl"
        tree = staging / "plain"
        packet = await export_archive(owner, saved)
        summary = unpack(saved, tree, packet["sha256"])
        assert summary["records"] == 8 and packet["versions"] == 9
        links = json.loads((tree / "views" / "references.json").read_bytes())
        guide(staging, links[EVENT])
        repacked = Path(tmp) / "repacked.jsonl"
        repack(tree, repacked, packet["sha256"])
        assert saved.read_bytes() == repacked.read_bytes()
        pretty(staging / "questions.json", answers)
        pretty(staging / "integrity.json", packet)
        staging.rename(target)
    print(f"PASS offline example, 8 records, 9 revisions, 7 reader queries, {target}", flush=True)


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1]), Path(sys.argv[2])))
