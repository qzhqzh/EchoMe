"""Isolated local archive rehearsal. Never points at an existing database or real HOME."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import shlex
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
HUB = ROOT / "hub"
HUB_PYTHON = HUB / ".venv" / "bin" / "python"
IMAGE = "pgvector/pgvector:pg16"
# This script is invoked by the client package. Only the isolated Hub interpreter
# imports the server modules and creates the ordinary synthetic test account.
LOGIN = """
import asyncio,json,os,uuid
from pathlib import Path
from sqlalchemy.engine import make_url
from app.core import database
from app.core.config import settings
from app.core.jwt import create_access_token
from app.models import User

async def initialize():
    u=make_url(settings.database_url)
    if u.host!='127.0.0.1' or u.database!='echome_test_archive_lab':
        raise RuntimeError("not an archive lab")
    user=User(id=uuid.uuid4(),github_id=-131,username='archive-lab',role='user')
    async with database.async_session_factory() as session,session.begin():
        session.add(user)
    auth,_=create_access_token(user.id,user.username,user.role)
    config=Path.home()/'.echome'/'config.yaml'
    config.parent.mkdir()
    config.write_text(json.dumps({'hub_url':os.environ['LAB_HUB'],'token':auth}))
    await database.engine.dispose()
asyncio.run(initialize())
"""


def run(*args: str, cwd: Path | None = None, env: dict[str, str] | None = None) -> str:
    result = subprocess.run(
        list(args), capture_output=True, text=True, check=True, timeout=60, cwd=cwd, env=env
    )
    return result.stdout.strip()


@contextmanager
def postgres(directory: Path) -> Iterator[str]:
    password = secrets.token_hex(32)
    env = directory / "pg.env"
    env.write_text(
        "POSTGRES_DB=echome_test_archive_lab\nPOSTGRES_USER=archive_lab\n"
        f"POSTGRES_PASSWORD={password}\n"
    )
    name = "echome-archive-lab-" + uuid.uuid4().hex[:12]
    container = run(
        "docker",
        "run",
        "--rm",
        "--pull=never",
        "--detach",
        "--name",
        name,
        "--tmpfs",
        "/var/lib/postgresql/data:rw,size=768m",
        "--publish",
        "127.0.0.1::5432",
        "--env-file",
        str(env),
        IMAGE,
    )
    try:
        host, port = run("docker", "port", container, "5432/tcp").split(":")
        if host != "127.0.0.1" or not port.isdigit():
            raise RuntimeError("nonlocal Docker port")
        for _ in range(80):
            if (
                subprocess.run(
                    [
                        "docker",
                        "exec",
                        container,
                        "pg_isready",
                        "-h",
                        "127.0.0.1",
                        "-U",
                        "archive_lab",
                        "-d",
                        "echome_test_archive_lab",
                    ],
                    capture_output=True,
                    timeout=4,
                ).returncode
                == 0
            ):
                break
            time.sleep(0.25)
        else:
            raise RuntimeError("archive lab database did not start")
        yield f"postgresql+asyncpg://archive_lab:{password}@127.0.0.1:{port}/echome_test_archive_lab"
    finally:
        run("docker", "stop", "--time", "3", container)


def make_profiles(root: Path, url: str, benchmark: bool) -> None:
    profiles = root / "profiles"
    profiles.mkdir()
    grants = []
    stop = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    accounts = [
        ("owner", "owner", "demo"),
        ("reader", "reader", "demo"),
        ("ops", "member", "demo"),
        ("other", "member", "demo"),
        ("restore", "owner", "copy"),
    ]
    if benchmark:
        accounts.extend([("bench", "owner", "bench"), ("holdout", "owner", "holdout")])
    for actor, role, owner in accounts:
        token = "eca_" + secrets.token_urlsafe(32)
        (profiles / (actor + ".json")).write_text(
            json.dumps(
                {
                    "url": url,
                    "token": token,
                    "role": role,
                    "member_hints": actor == "ops",
                }
            )
        )
        grants.append(
            {
                "actor": actor,
                "owner": owner,
                "role": role,
                "expires_at": stop,
                "sha256": hashlib.sha256(token.encode()).hexdigest(),
            }
        )
    (root / "grants.json").write_text(json.dumps(grants))
    (root / "synthetic-only").touch()


def local_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def verify(
    root: Path, url: str, env: dict[str, str], benchmark: bool, example: Path | None
) -> None:
    with httpx.Client(trust_env=False, timeout=1) as client:
        for _ in range(80):
            try:
                if client.get(url + "/health").json().get("status") == "ok":
                    break
            except (httpx.HTTPError, ValueError):
                pass
            time.sleep(0.25)
        else:
            raise RuntimeError("archive lab Hub did not start")
    client_env = {"HOME": env["HOME"], "PATH": env["PATH"], "PYTHONUTF8": "1"}
    subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "smoke_archive.py"), str(root)],
        cwd=root,
        env=client_env,
        check=True,
        timeout=180,
    )
    if benchmark:
        for corpus in ("bench", "holdout"):
            print(f"Running {corpus} in its own empty archive", flush=True)
            subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "scripts" / "eval_archive_recall.py"),
                    "archive",
                    "--port",
                    str(httpx.URL(url).port),
                    "--test-profile",
                    str(root / "profiles" / f"{corpus}.json"),
                    "--output",
                    str(root / f"{corpus}.json"),
                    *(["--holdout"] if corpus == "holdout" else []),
                ],
                cwd=root,
                env=client_env,
                check=True,
                timeout=180,
            )
    if example:
        subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts" / "archive_example.py"),
                str(root),
                str(example.absolute()),
            ],
            cwd=root,
            env=client_env,
            check=True,
            timeout=180,
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--serve", action="store_true", help="keep local synthetic lab until Ctrl+C"
    )
    parser.add_argument("--embeddings", action="store_true", help="use BGE-M3 on 127.0.0.1:20002")
    parser.add_argument(
        "--benchmark", action="store_true", help="also replay both synthetic retrieval sets"
    )
    parser.add_argument(
        "--example", type=Path, help="save an offline synthetic archive in a new directory"
    )
    args = parser.parse_args()
    if args.example and (
        args.example.exists() or args.example.is_symlink() or not args.example.parent.is_dir()
    ):
        parser.error("--example requires a new directory under an existing parent")
    if not HUB_PYTHON.is_file():
        raise SystemExit("Run uv sync --project hub --locked --extra dev first")
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix="echome-archive-") as tmp:
        root = Path(tmp)
        (root / "home").mkdir()
        port = local_port()
        url = f"http://127.0.0.1:{port}"
        make_profiles(root, url, args.benchmark)
        with postgres(root) as database:
            env = {
                "HOME": str(root / "home"),
                "PATH": os.environ["PATH"],
                "LAB_HUB": url,
                "PYTHONPATH": str(HUB),
                "PYTHONUTF8": "1",
                "ECHOME_DATABASE_URL": database,
                "ECHOME_DEBUG": "false",
                "ECHOME_AUTH_TOKEN": "",
                "ECHOME_JWT_SECRET": secrets.token_hex(32),
                "ECHOME_JWT_EXPIRE_DAYS": "1",
                "ECHOME_ARCHIVE_GRANTS_FILE": str(root / "grants.json"),
                "ECHOME_ARCHIVE_EMBEDDINGS_ENABLED": str(args.embeddings),
                "ECHOME_EMBEDDING_URL": "http://127.0.0.1:20002"
                if args.embeddings
                else "http://127.0.0.1:1",
                "ECHOME_CORS_ORIGINS": url,
                "ECHOME_KNOWLEDGE_STORAGE_PATH": str(root / "knowledge"),
            }
            run(str(HUB_PYTHON), "-m", "alembic", "upgrade", "head", cwd=HUB, env=env)
            run(str(HUB_PYTHON), "-c", LOGIN, cwd=root, env=env)
            server = subprocess.Popen(
                [
                    str(HUB_PYTHON),
                    "-m",
                    "uvicorn",
                    "app.main:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                    "--no-access-log",
                    "--log-level",
                    "warning",
                ],
                env=env,
                cwd=root,
            )
            try:
                verify(root, url, env, args.benchmark, args.example)
                if args.serve:
                    print(f"Synthetic only. {url}/health  Stop with Ctrl+C.", flush=True)
                    # Do not inherit the caller's real Hub URL, profile or token.
                    print(
                        shlex.join(
                            [
                                "env",
                                "-i",
                                "PYTHONUTF8=1",
                                f"HOME={root}/home",
                                "ECHOME_MCP_PROFILE=core",
                                f"ECHOME_ARCHIVE_PROFILE={root}/profiles/reader.json",
                                str(Path(sys.executable).parent / "echome"),
                                "mcp",
                                "serve",
                            ]
                        ),
                        flush=True,
                    )
                    server.wait()
            finally:
                if server.poll() is None:
                    server.terminate()
                    try:
                        server.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        server.kill()
                        server.wait()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except subprocess.CalledProcessError as exc:
        step = next(
            (Path(item).name for item in exc.cmd if str(item).endswith(".py")),
            Path(exc.cmd[0]).name,
        )
        raise SystemExit(
            f"Archive lab step {step} failed ({exc.returncode}). "
            + (f"Check Docker access and the local {IMAGE} image." if step == "docker" else "")
        ) from None
